"""#boarding, the starboard: a post far more popular than usual is reposted.

Every reaction is recorded (vezina.boarding.store) and a post's score is its
unique reactors (see vezina.boarding.rules for the bar). Once a post clears
the bar, its reactions are re-read from Discord (so a missed event can't board
it, or keep it off), then the #boarding webhook posts a Vezina header (how many
reacted, with what, who, where, when) followed by a copy of the post under the
author's name marked BOARDED_SUFFIX. Posts by bots and webhooks (role
selectors, feeds; link-fixer reposts stand for their member) are never scored,
nor are reactors too new to count (alt guard, rules.established). Reactions on
posts past max_age_days are ignored, removals too: their reactors are pruned,
so a recount would zero a score that stays in the average. The original is
never touched; if it is deleted later (by its author or a moderator), the
#boarding posts go too.

Only posts every member can see are boarded: channels @everyone and the minor
role may view, not NSFW, not private threads, not parked (Archive/Legacy) and
not #boarding itself. Team categories, #women-in-hockey, staff and exile
channels are therefore never boarded, so nothing leaks to a wider audience.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.boarding import rules, store
from vezina.linkfix import store as linkfix_store
from vezina.services.guild import live_text_channel
from vezina.services.loops import survive
from vezina.services.quiet_deletes import mark as mark_quiet
from vezina.services.text import NO_PINGS
from vezina.services.webhooks import (
    DEFAULT_USERNAME,
    channel_webhook,
    forget_channel_webhook,
    member_webhook_name,
    send_webhook,
)

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
WEBHOOK_KEY = "boarding.webhook"
REASON = "Vezina #boarding"
BOARDED_SUFFIX = " (boarded)"  # the copy's name: a repost, not the member speaking


def boardable(channel: Any, guild: Any, minor_role_name: str) -> bool:
    """Whether posts in `channel` may be boarded: every member, minors included,
    can see it (so #boarding shows them to no one new)."""
    if isinstance(channel, discord.Thread):
        if channel.type is discord.ChannelType.private_thread:
            return False
        channel = channel.parent
    if channel is None or not hasattr(channel, "permissions_for"):
        return False
    if channel.name == names.BOARDING or getattr(channel, "nsfw", False):
        return False
    category = getattr(channel, "category", None)
    if category is not None and names.is_parked_category(category.name):
        return False
    if not channel.permissions_for(guild.default_role).view_channel:
        return False
    minor = discord.utils.get(guild.roles, name=minor_role_name)
    return minor is None or channel.permissions_for(minor).view_channel


def too_old(message_id: int, now: datetime, max_age_days: int) -> bool:
    return discord.utils.snowflake_time(message_id) < now - timedelta(days=max_age_days)


def shown_emojis(message: Any, guild: Any) -> list[str]:
    """The post's emojis, most used first; other servers' custom emojis are left
    out (they may not render)."""
    out = []
    for reaction in sorted(message.reactions, key=lambda r: -r.count):
        emoji = reaction.emoji
        if isinstance(emoji, str) or getattr(emoji, "guild_id", None) == guild.id:
            out.append(str(emoji))
    return out


class Boarding(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.prune.start()

    async def cog_unload(self) -> None:
        self.prune.cancel()

    @property
    def config(self) -> Any:
        return self.bot.config.boarding

    def counts(self, member: Any, now: datetime) -> bool:
        """Whether `member`'s reactions count: a member, not a bot, not too new."""
        if member is None or member.bot:
            return False
        return rules.established(
            member.created_at,
            member.joined_at,
            now,
            min_account_days=self.config.min_account_days,
            min_member_days=self.config.min_member_days,
        )

    def bot_authored(self, guild: Any, author_id: int | None) -> bool:
        """The author is Vezina or a bot member (seen from the reaction event;
        webhook posts are caught once fetched, see board)."""
        bot_user = self.bot.user
        if bot_user is not None and author_id == bot_user.id:
            return True
        member = guild.get_member(author_id) if author_id else None
        return member is not None and member.bot

    # --- reaction tracking -------------------------------------------------

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if not self.config.enabled or payload.guild_id is None:
            return
        now = datetime.now(UTC)
        if not self.counts(payload.member, now):
            return
        guild = self.bot.get_guild(payload.guild_id)
        channel = guild.get_channel_or_thread(payload.channel_id) if guild else None
        if channel is None or not boardable(channel, guild, self.bot.config.roles.minor):
            return
        if too_old(payload.message_id, now, self.config.max_age_days):
            return
        reposted_by = await linkfix_store.author_of(self.bot.db, payload.message_id)
        if reposted_by is None and self.bot_authored(guild, payload.message_author_id):
            return
        if payload.user_id == (reposted_by or payload.message_author_id):
            return  # reacting to your own post doesn't count
        post = await store.add_reaction(
            self.bot.db, payload.message_id, channel.id, payload.user_id, str(payload.emoji)
        )
        if not post.boarded:
            await self.consider(guild, channel, post)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if self.frozen(payload.message_id):
            return
        await store.remove_reaction(
            self.bot.db, payload.message_id, payload.user_id, str(payload.emoji)
        )

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        if self.frozen(payload.message_id):
            return
        await store.clear_reactions(self.bot.db, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(
        self, payload: discord.RawReactionClearEmojiEvent
    ) -> None:
        if self.frozen(payload.message_id):
            return
        await store.clear_reactions(self.bot.db, payload.message_id, str(payload.emoji))

    def frozen(self, message_id: int) -> bool:
        """Past max_age_days a post's score is final (its reactors were pruned)."""
        return too_old(message_id, datetime.now(UTC), self.config.max_age_days)

    # --- boarding ----------------------------------------------------------

    def qualifies(self, reactors: int, stats: rules.Stats) -> bool:
        return rules.qualifies(
            reactors,
            stats,
            min_reactors=self.config.min_reactors,
            min_history=self.config.min_history,
        )

    async def consider(self, guild: Any, channel: Any, post: store.Post) -> None:
        """Board the post if it clears the bar. The claim makes sure two reactions
        arriving together board it once; a failure releases it for a later try."""
        if post.reactors < self.config.min_reactors:
            return  # most reactions: no need to read the history
        window = datetime.now(UTC) - timedelta(days=rules.STATS_WINDOW_DAYS)
        stats = await store.stats(
            self.bot.db,
            excluding=post.message_id,
            since_message_id=discord.utils.time_snowflake(window),
        )
        if not self.qualifies(post.reactors, stats):
            return
        if not await store.claim(self.bot.db, post.message_id):
            return
        try:
            posted = await self.board(guild, channel, post.message_id, stats)
        except discord.NotFound:
            posted = False  # the post was deleted meanwhile (or the webhook, see board)
        except discord.HTTPException as exc:
            log.warning("boarding message %s failed: %s", post.message_id, exc)
            posted = False
        except BaseException:
            await store.release(self.bot.db, post.message_id)
            raise
        if not posted:
            await store.release(self.bot.db, post.message_id)

    async def recount(self, guild: Any, message: Any, author_id: int | None) -> int:
        """Re-read every reaction from Discord; stores and returns unique reactors
        (those who count: see counts)."""
        now = datetime.now(UTC)
        pairs = set()
        for reaction in message.reactions:
            async for user in reaction.users():
                if user.id != author_id and self.counts(guild.get_member(user.id), now):
                    pairs.add((user.id, str(reaction.emoji)))
        return await store.replace_reactions(self.bot.db, message.id, message.channel.id, pairs)

    async def board(self, guild: Any, channel: Any, message_id: int, stats: rules.Stats) -> bool:
        """Post the header and the copy in #boarding; False if it no longer qualifies."""
        target = live_text_channel(guild, names.BOARDING)
        if target is None:
            log.warning("#%s missing; run /setup", names.BOARDING)
            return False
        message = await channel.fetch_message(message_id)
        reposted_by = await linkfix_store.author_of(self.bot.db, message.id)
        if reposted_by is None and (message.author.bot or message.webhook_id is not None):
            await store.forget(self.bot.db, [message.id])  # out of the average too
            return False
        author_id = reposted_by or message.author.id
        reactors = await self.recount(guild, message, author_id)
        if not self.qualifies(reactors, stats):
            return False
        member = guild.get_member(author_id) if author_id else None
        who = member or message.author
        header = rules.header(
            reactors=reactors,
            emojis=shown_emojis(message, guild),
            author=f"<@{author_id}>",
            channel=channel.mention,
            created_at=message.created_at,
            jump_url=message.jump_url,
        )
        fits = rules.fit_attachments([a.size for a in message.attachments], guild.filesize_limit)
        files = [
            await a.to_file(spoiler=a.is_spoiler())
            for a, ok in zip(message.attachments, fits, strict=True)
            if ok
        ]
        extras = [a.url for a, ok in zip(message.attachments, fits, strict=True) if not ok]
        extras += [f"*(sticker: {s.name})*" for s in message.stickers]
        embeds = [e for e in message.embeds if e.type == "rich"][:10]  # previews regenerate
        url = await channel_webhook(self.bot.db, WEBHOOK_KEY, target, REASON)
        bot_user = self.bot.user
        try:
            head = await send_webhook(
                self.bot,
                url,
                content=header,
                username=DEFAULT_USERNAME,
                avatar_url=bot_user.display_avatar.url if bot_user else None,
                allowed_mentions=NO_PINGS,
                wait=True,
            )
            try:
                copy = await send_webhook(
                    self.bot,
                    url,
                    content=rules.copy_content(message.content, extras),
                    username=member_webhook_name(who.display_name, BOARDED_SUFFIX),
                    avatar_url=who.display_avatar.url,
                    files=files,
                    embeds=embeds,
                    allowed_mentions=NO_PINGS,
                    wait=True,
                )
            except discord.HTTPException:
                await self.retract(head)  # no header without its post
                raise
        except discord.NotFound:  # webhook deleted by hand: a new one next time
            await forget_channel_webhook(self.bot.db, WEBHOOK_KEY)
            raise
        await store.set_board_messages(
            self.bot.db, message.id, head.id if head else None, copy.id if copy else None
        )
        log.info("boarded message %s (%d reactors)", message.id, reactors)
        return True

    async def retract(self, sent: Any) -> None:
        if sent is None:
            return
        mark_quiet(self.bot, sent.id)
        try:
            await sent.delete()
        except discord.HTTPException as exc:
            log.warning("could not retract #boarding header %s: %s", sent.id, exc)

    # --- originals deleted -------------------------------------------------

    async def unboard(self, guild_id: int | None, message_ids: Any) -> None:
        shown = await store.forget(self.bot.db, message_ids)
        guild = self.bot.get_guild(guild_id) if guild_id else None
        target = live_text_channel(guild, names.BOARDING) if guild else None
        if not shown or target is None:
            return
        for board_id in shown:
            mark_quiet(self.bot, board_id)  # housekeeping: #mod-log skips it
            try:
                await target.get_partial_message(board_id).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                log.warning("could not remove #boarding post %s: %s", board_id, exc)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.unboard(payload.guild_id, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.unboard(payload.guild_id, payload.message_ids)

    # --- retention ---------------------------------------------------------

    @tasks.loop(hours=1)
    @survive
    async def prune(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(days=self.config.max_age_days)
        await store.prune_reactions(self.bot.db, discord.utils.time_snowflake(cutoff))

    @prune.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Boarding(bot))
