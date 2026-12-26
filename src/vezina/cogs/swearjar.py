"""Swear jar: members' swearing counted and announced in the opt-in #swear-jar.

Counts come from messages moderation leaves up (`on_clean_message`): what it
removes (a wall of swearing, slurs) and edits never count, nor do bots,
webhooks (the link fixer's reposts would count twice) and app replies, nor the
mods-only categories, #exile and #swear-jar itself. They are made with the
excess-cussing detector's own matcher (`Moderation.profanity_matcher`:
profanity.txt less /wordlist removals, rebuilt by /wordlist), per term, and
kept per message and per member (vezina.swearjar.store). Every member is
counted, whether or not they see #swear-jar. A counted message deleted later
(by its author, a moderator, moderation's own late verdicts, a purge, its
thread's deletion) has its counts taken back, silently. So does one deleted
before its counts were recorded (a /cutover swears batch, live counting's
awaits in moderation): the latest DELETED_REMEMBERED deleted message ids are
kept, and counts just recorded for one of them are taken back at once.

/cutover swears (`start_backfill`, moderators) counts earlier messages: the
history of every counted channel and thread the bot can read, with the same
rules, in the background. Each message is counted once, so a rerun, or a
message live counting already counted, adds nothing; #swear-jar gets no line.

#swear-jar gets one line per swearing message: who, where, when and their
total, never the word (vezina.swearjar.rules.feed_line). "Where" is "a private
channel" for a channel #boarding wouldn't repost from (cogs.boarding.boardable:
not every member, minors included, sees it; a private thread), so #swear-jar
shows no one which hidden channel a member swore in. Lines are batched every
FLUSH_SECONDS into as few messages as fit (like #mod-log), ping no one, and are
dropped, not kept, while the channel is missing.

/swearjar join | leave toggles the role that sees the channel (like
/newsfeed); /swearjar leaders [word] answers publicly, without pings. Counts
are filed under the term the matcher names (WordMatcher.find: "pricks" under
pr1ck, "fucks" under fuck), so word: is resolved the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.bot import bot_of
from vezina.cogs.boarding import boardable
from vezina.cogs.moderation import COG_NAME as MODERATION_COG
from vezina.cogs.moderation import Moderation
from vezina.cogs.onboarding import toggle_role
from vezina.moderation.wordlists import REGEX_PREFIX, WordMatcher
from vezina.modlog import record
from vezina.modlog.format import pack
from vezina.services.choices import CHOICE_NAME_MAX, MAX_CHOICES
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.replies import reply, reply_late
from vezina.services.text import NO_PINGS, clip
from vezina.swearjar import store
from vezina.swearjar.rules import (
    BackfillTally,
    MessageSwears,
    board_lines,
    counted_in,
    family,
    feed_line,
    offered,
    swears_in,
)

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "SwearJar"
FLUSH_SECONDS = 5
PENDING_MAX = 200  # lines waiting for the next batch; older ones are dropped
BOARD_SIZE = 10
COLOUR = 0xC0392B
FOOTER_MAX = 2048  # Discord's limit on an embed footer
BACKFILL_BATCH = 100  # swearing messages recorded per transaction by /cutover swears
BACKFILL_RUNNING = "A swear jar count is already running; its result will come here."
DELETED_REMEMBERED = 10_000  # deleted message ids kept (SwearJar.deleted_ids)


def profanity_matcher(bot: Any) -> WordMatcher | None:
    """The matcher excess cussing uses; None without the Moderation cog (then
    no message reaches on_clean_message anyway)."""
    cog = bot.get_cog(MODERATION_COG)
    return cog.profanity_matcher() if isinstance(cog, Moderation) else None


async def word_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Counted terms (one per word: what counts are filed under) for what was
    typed, most counted first: the term the matcher finds in it ("fucks" is
    fuck), then those starting with it (rules.offered). Terms too long for a
    choice are left out (one would fail the whole answer)."""
    bot = bot_of(interaction)
    terms = await store.terms_with_counts(bot.db)
    matcher = profanity_matcher(bot)
    found = matcher.find(current) if matcher is not None and current.strip() else None
    shown = [t for t in terms if len(t) <= CHOICE_NAME_MAX and (t == found or offered(t, current))]
    shown.sort(key=lambda t: t != found)  # stable: the rest stay most counted first
    return [app_commands.Choice(name=t, value=t) for t in shown][:MAX_CHOICES]


class SwearJar(commands.Cog, name=COG_NAME):
    group = app_commands.Group(
        name="swearjar", description="The swear jar: who swears the most", guild_only=True
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.pending: list[str] = []
        self.backfill_task: asyncio.Task[None] | None = None  # /cutover swears
        # the latest deleted message ids, oldest first (remember_deleted)
        self.deleted_ids: OrderedDict[int, None] = OrderedDict()

    async def cog_load(self) -> None:
        self.flush.start()

    async def cog_unload(self) -> None:
        """Stop the loop and a /cutover swears run, and post what is still
        queued (a shutdown or reload)."""
        self.flush.cancel()
        if self.backfill_task is not None:
            self.backfill_task.cancel()
        try:
            await self.post_pending()
        except Exception:  # never stop the rest of the shutdown
            log.exception("could not post the last #%s batch", names.SWEAR_JAR)

    # --- Counting ------------------------------------------------------------

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        """Count a message moderation left up (flagged LOW ones too: they stay
        up). One /cutover swears already counted gets no line."""
        matcher = profanity_matcher(self.bot)
        swears = swears_in(message, matcher) if matcher is not None else None
        if swears is None:
            return
        added, total = await store.count_message(self.bot.db, swears)
        if await self.retract_deleted([message.id]) or not added:
            return
        # a channel #boarding keeps private stays unnamed (a thread: its parent decides)
        public = boardable(message.channel, message.guild, self.bot.config.roles.minor)
        where = message.channel.id if public else None
        self.queue(feed_line(swears.user_id, where, swears.at, added, total))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Take a deleted message's counts back (raw: uncached messages too)."""
        self.remember_deleted([payload.message_id])
        await store.retract(self.bot.db, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        self.remember_deleted(payload.message_ids)
        await store.retract(self.bot.db, payload.message_ids)

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """Take a deleted thread's counts back: its messages get no delete events."""
        await store.retract_channel(self.bot.db, payload.thread_id)

    def remember_deleted(self, message_ids: Iterable[int]) -> None:
        """Note deleted messages before their counts are taken back (no await
        in between): counts recorded for one after that are taken back by
        retract_deleted."""
        for message_id in message_ids:
            self.deleted_ids[message_id] = None
            self.deleted_ids.move_to_end(message_id)
        while len(self.deleted_ids) > DELETED_REMEMBERED:
            self.deleted_ids.popitem(last=False)

    async def retract_deleted(self, message_ids: Iterable[int]) -> set[int]:
        """Take back the counts just recorded for those of `message_ids`
        deleted meanwhile (their delete event came first); returns them."""
        gone = {m for m in message_ids if m in self.deleted_ids}
        if gone:
            await store.retract(self.bot.db, gone)
        return gone

    # --- /cutover swears -------------------------------------------------------

    async def start_backfill(self, interaction: discord.Interaction) -> None:
        """/cutover swears: answer at once, count the server's earlier messages
        in the background (one run at a time) and report when done."""
        guild = interaction.guild
        assert guild is not None  # the /cutover group is guild_only
        if self.backfill_task is not None and not self.backfill_task.done():
            await reply(interaction, BACKFILL_RUNNING)
            return
        matcher = profanity_matcher(self.bot)
        if matcher is None:
            await reply(interaction, "The swear jar can't count without the moderation cog.")
            return
        # set before the first await: a second /cutover swears meanwhile finds it
        # (the task only answers when its scan is done)
        self.backfill_task = asyncio.create_task(self.run_backfill(interaction, guild, matcher))
        await reply(
            interaction,
            "Counting swearing in earlier messages in the background (nothing is "
            f"posted to #{names.SWEAR_JAR}); the result will come here.",
        )

    async def run_backfill(
        self, interaction: discord.Interaction, guild: discord.Guild, matcher: WordMatcher
    ) -> None:
        try:
            tally = await self.backfill(guild, matcher)
        except Exception as exc:  # what was recorded stays: a rerun adds the rest
            log.exception("/cutover swears failed")
            text = f"The swear jar count failed part way ({type(exc).__name__}); rerun it."
        else:
            text = tally.report()
            record(
                self.bot,
                "swear_backfill",
                f"🤬 {interaction.user.mention} ran /cutover swears: "
                f"{tally.scanned:,} messages read, {tally.counted:,} swearing messages "
                f"newly counted, {len(tally.skipped):,} channels skipped (no access)",
                by=interaction.user.id,
                scanned=tally.scanned,
                counted=tally.counted,
                channels=tally.channels,
                skipped=len(tally.skipped),
            )
        try:
            await reply_late(interaction, text)
        except discord.HTTPException:
            log.warning("could not report /cutover swears: %s", text)

    async def backfill(self, guild: discord.Guild, matcher: WordMatcher) -> BackfillTally:
        """Count every earlier member message in the counted channels and
        threads the bot can read; those it can't are skipped."""
        tally = BackfillTally()
        async for channel in self.backfill_channels(guild):
            if not counted_in(channel):
                continue
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.read_message_history):
                tally.skipped.append(channel.mention)
                continue
            try:
                await self.backfill_channel(channel, matcher, tally)
            except discord.Forbidden:
                tally.skipped.append(channel.mention)
                continue
            except discord.NotFound:  # deleted meanwhile
                continue
            tally.channels += 1
        return tally

    async def backfill_channels(self, guild: discord.Guild) -> AsyncIterator[Any]:
        """Every channel with messages: text (announcement too) and voice
        channels' chat, active threads (forum posts too), then each text
        channel's and forum's archived public threads (skipped where the bot
        can't list them); each once."""
        seen: set[int] = set()
        for channel in [*guild.text_channels, *guild.voice_channels, *guild.threads]:
            if channel.id not in seen:
                seen.add(channel.id)
                yield channel
        for parent in [*guild.text_channels, *guild.forums]:
            if not counted_in(parent):
                continue
            perms = parent.permissions_for(guild.me)
            if not (perms.view_channel and perms.read_message_history):
                continue  # its own messages (a forum has none) are reported skipped
            try:
                async for thread in parent.archived_threads(limit=None):
                    if thread.id not in seen:
                        seen.add(thread.id)
                        yield thread
            except (discord.Forbidden, discord.NotFound):
                continue

    async def backfill_channel(
        self, channel: Any, matcher: WordMatcher, tally: BackfillTally
    ) -> None:
        """Count `channel`'s history into the store, BACKFILL_BATCH swearing
        messages per transaction (discord.py's iterator paces the requests)."""
        batch: list[MessageSwears] = []
        async for message in channel.history(limit=None):
            tally.scanned += 1
            # a current member's: one who left has no profile to purge it with
            if message.guild is None or message.guild.get_member(message.author.id) is None:
                continue
            if (swears := swears_in(message, matcher)) is not None:
                batch.append(swears)
            if len(batch) >= BACKFILL_BATCH:
                tally.counted += await self.record_batch(batch)
                batch = []
        if batch:
            tally.counted += await self.record_batch(batch)

    async def record_batch(self, batch: list[MessageSwears]) -> int:
        """Record a backfill batch, less the messages deleted while it was
        read; returns how many swearing messages were newly counted."""
        added = await store.record(self.bot.db, batch)
        gone = await self.retract_deleted(m.message_id for m in batch)
        return len(added.keys() - gone)

    # --- Feed ------------------------------------------------------------------

    def queue(self, line: str) -> None:
        """Post `line` to #swear-jar with the next batch."""
        self.pending.append(line)
        del self.pending[:-PENDING_MAX]

    @tasks.loop(seconds=FLUSH_SECONDS)
    @survive
    async def flush(self) -> None:
        await self.post_pending()

    @flush.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def post_pending(self) -> None:
        if not self.pending:
            return
        guild = main_guild(self.bot)
        channel = live_text_channel(guild, names.SWEAR_JAR) if guild else None
        if channel is None:  # (an archived #swear-jar doesn't count)
            self.pending.clear()  # dropped: nothing piles up until /setup makes it
            return
        chunks, self.pending = pack(self.pending), []
        for i, chunk in enumerate(chunks):
            try:
                await channel.send(chunk, allowed_mentions=NO_PINGS)
            except discord.HTTPException as exc:
                log.warning("could not post to #%s (retrying): %s", names.SWEAR_JAR, exc)
                self.pending = [*chunks[i:], *self.pending][-PENDING_MAX:]
                return

    # --- Commands --------------------------------------------------------------

    @group.command(name="join", description="Show #swear-jar")
    async def join(self, interaction: discord.Interaction) -> None:
        if await toggle_role(interaction, self.bot.config.roles.swear_jar, True):
            await interaction.response.send_message(
                f"You joined the swear jar: #{names.SWEAR_JAR} is now visible.", ephemeral=True
            )

    @group.command(name="leave", description="Hide #swear-jar")
    async def leave(self, interaction: discord.Interaction) -> None:
        if await toggle_role(interaction, self.bot.config.roles.swear_jar, False):
            await interaction.response.send_message(
                f"You left the swear jar: #{names.SWEAR_JAR} is hidden. "
                "Your swearing is still counted.",
                ephemeral=True,
            )

    @group.command(name="leaders", description="Who swears the most, overall or for one word")
    @app_commands.describe(word="One word (its listed longer forms count too)")
    @app_commands.autocomplete(word=word_autocomplete)
    async def leaders(self, interaction: discord.Interaction, word: str | None = None) -> None:
        terms: frozenset[str] | None = None
        term = None
        if word is not None:
            known = await self.known_terms()
            term = self.listed_term(word, known)
            if term is None:  # refused before the public answer starts
                await interaction.response.send_message(
                    "The swear jar doesn't count that word.", ephemeral=True
                )
                return
            terms = family(term, known)
        await interaction.response.defer(thinking=True)  # public: the board is for everyone
        try:
            board = await store.leaders(self.bot.db, BOARD_SIZE, terms)
        except sqlite3.Error:
            log.exception("could not read the swear jar board")
            # the first followup would fill the public "thinking" message (its
            # ephemeral flag ignored): drop that message so the error is private
            with contextlib.suppress(discord.HTTPException):
                await interaction.delete_original_response()
            await interaction.followup.send(
                "Couldn't read the swear jar; try again.", ephemeral=True
            )
            return
        empty = "Nobody has sworn yet." if term is None else "Nobody has said that one yet."
        embed = discord.Embed(
            title="Swear jar" if term is None else f"Swear jar: {term}",
            description="\n".join(board_lines(board)) or empty,
            colour=COLOUR,
        )
        if terms is not None and len(terms) > 1:
            embed.set_footer(text=clip("Counts " + ", ".join(sorted(terms)), FOOTER_MAX))
        await interaction.followup.send(embed=embed, allowed_mentions=NO_PINGS)

    async def known_terms(self) -> frozenset[str]:
        """The listed profanity terms and the terms with counts (a word
        /wordlist removed since keeps its board)."""
        matcher = profanity_matcher(self.bot)
        listed = matcher.terms if matcher is not None else frozenset()
        return listed | frozenset(await store.terms_with_counts(self.bot.db))

    def listed_term(self, word: str, known: frozenset[str]) -> str | None:
        """The term `word`'s counts are filed under: the one the matcher finds
        in it ("prick" is pr1ck, "fucks" fuck, "FUUUCK" fuck), else a known term
        it names (one /wordlist removed since); None when it holds neither. A
        `re:` entry must be named exactly as listed."""
        if word.startswith(REGEX_PREFIX):
            return word if word in known else None
        matcher = profanity_matcher(self.bot)
        if matcher is not None and (found := matcher.find(word)) is not None:
            return found
        typed = " ".join(word.casefold().split())
        return typed if typed in known else None


async def setup(bot: Vezina) -> None:
    await bot.add_cog(SwearJar(bot))
