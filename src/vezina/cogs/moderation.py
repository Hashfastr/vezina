"""Moderation cog: run detectors on every message and act on the verdicts.

SECURITY: quarantine (mute until a moderator acts), delete, urgent @mention.
HIGH: mute (timeout) the author, delete the offending messages, and post a
report to #mod-reports that @mentions the moderator role. WARN: delete the
message, warn the member (DM, else a short self-deleting note in the channel)
and post a report with no mentions. LOW: post a report with no mentions; the
message stays up and still reaches the link fixer (`CLEAN_MESSAGE`, flagged).
Reports carry persistent buttons (DynamicItem, so they work after a restart)
letting a moderator unmute, keep muted, mute, dismiss or ban.

Quarantine (SECURITY): attachments are sniffed (first 64 KiB) before the
detectors run; on a verdict the files are downloaded into an encrypted ZIP
(vezina.moderation.evidence) before the messages are deleted, posted after the
report and saved beside the database. The member stays timed out, renewed
hourly, until Unmute or Ban on a report (or a moderator lifting the timeout).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.bot import bot_of
from vezina.linkfix import store as linkfix_store
from vezina.moderation import quarantine
from vezina.moderation.actions import (
    QUARANTINE_MINUTES,
    IncidentThrottle,
    MessageIndex,
    Response,
    plan_response,
)
from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    build_detectors,
    evaluate,
    evaluate_edit,
)
from vezina.moderation.evidence import Evidence, build_evidence, evidence_dir, evidence_text, save
from vezina.moderation.fetch import AttachmentFetcher
from vezina.moderation.filetypes import is_dangerous_name, sniff
from vezina.moderation.notice import action_notice, warning_notice
from vezina.moderation.reports import (
    STATUS_BY_ACTION,
    claim,
    create_report,
    handled_embed,
    report_embed,
    set_status,
)
from vezina.moderation.security import extract_urls
from vezina.moderation.wordlists import Wordlists
from vezina.modlog import record
from vezina.permissions import is_admin, is_server_mod, moderator_role, outranks
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.text import REASON_MAX, clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "Moderation"
# Dispatched (on_clean_message) for each member message moderation leaves up:
# the detectors passed it, or it drew only LOW verdicts (a quiet report, nothing
# deleted); the latter with flagged=True. Features that act on messages (the
# link fixer) listen to it, not on_message, so nothing HIGH removes reaches them.
CLEAN_MESSAGE = "clean_message"

# action -> (label, style); custom_id is "mod:<action>:<report_id>:<user_id>".
BUTTONS = {
    "unmute": ("Unmute", discord.ButtonStyle.success),
    "keep": ("Keep muted", discord.ButtonStyle.secondary),
    "mute": ("Mute", discord.ButtonStyle.primary),
    "dismiss": ("Dismiss", discord.ButtonStyle.secondary),
    "ban": ("Ban", discord.ButtonStyle.danger),
}
HIGH_BUTTONS = ("unmute", "keep", "ban")
PING_SPACING = timedelta(seconds=60)
USER_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)
SCANNED_MAX = 5000  # remembered message scans (edits of older messages are re-scanned)
LOW_BUTTONS = ("mute", "dismiss", "ban")
CHANNEL_WARNING_SECONDS = 20  # a warning posted in the channel (DMs closed) then goes
CONTENT_MAX = 2000  # Discord's message length


def message_files(message: discord.Message) -> list[Any]:
    """The message's attachments, a forwarded message's (in its snapshots) too."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    return [*message.attachments, *(a for s in snapshots for a in s.attachments)]


def in_game_channel(channel: Any) -> bool:
    """Whether `channel` (or a thread's parent) is in the Games category. A
    thread whose parent isn't cached isn't (Thread.category would raise)."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    category = getattr(channel, "category", None)
    return getattr(category, "name", None) == names.GAMES


def to_message_info(message: discord.Message) -> MessageInfo:
    """Forwarded messages carry their text and files in snapshots, not content."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    content = "\n".join([message.content, *(s.content for s in snapshots if s.content)])
    files = message_files(message)
    return MessageInfo(
        message_id=message.id,
        author_id=message.author.id,
        channel_id=message.channel.id,
        content=content.strip("\n"),
        attachment_filenames=tuple(a.filename for a in files),
        created_at=message.created_at,
        account_created_at=message.author.created_at,
        in_game_channel=in_game_channel(message.channel),
    )


class ReportButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"mod:(?P<action>unmute|keep|mute|dismiss|ban):(?P<report_id>\d+):(?P<user_id>\d+)",
):
    def __init__(self, action: str, report_id: int, user_id: int) -> None:
        label, style = BUTTONS[action]
        super().__init__(
            discord.ui.Button(
                label=label, style=style, custom_id=f"mod:{action}:{report_id}:{user_id}"
            )
        )
        self.action, self.report_id, self.user_id = action, report_id, user_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: Any
    ) -> ReportButton:
        return cls(match["action"], int(match["report_id"]), int(match["user_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_report_action(interaction, self.action, self.report_id, self.user_id)


def report_view(severity: Severity, report_id: int, user_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in HIGH_BUTTONS if severity >= Severity.HIGH else LOW_BUTTONS:
        view.add_item(ReportButton(action, report_id, user_id))
    return view


TIMED_ACTIONS = ("unmute", "mute", "keep")  # actions that set or clear a timeout


async def _apply_action(
    action: str,
    guild: discord.Guild,
    user_id: int,
    clicker: Any,
    config: Any,
    quarantined: bool = False,
) -> str | None:
    """Do what the button says. Returns an error message for the clicker, or None.
    Keep muted on a quarantined member keeps the quarantine's long timeout."""
    reason = f"Report handled by {clicker}"
    if action == "ban":
        await guild.ban(discord.Object(id=user_id), reason=reason)
        return None
    if action in TIMED_ACTIONS:
        member = guild.get_member(user_id)
        if member is None:
            return "That user is no longer in the server."
        until = {
            "unmute": None,
            "mute": timedelta(minutes=config.moderation.timeout_minutes),
            # the automatic timeout is short; keeping them muted means longer
            "keep": timedelta(minutes=QUARANTINE_MINUTES)
            if quarantined
            else timedelta(hours=config.moderation.keep_muted_hours),
        }[action]
        await member.timeout(until, reason=reason)
    return None


def action_refusal(action: str, clicker: Any, target: Any, config: Any) -> str | None:
    """Why `clicker` may not take `action` on the reported member, or None. The bot
    acts with its own permissions, so the clicker's are checked here: the Discord
    permission for the action, and the role order (no acting on equals, superiors
    or other moderators, as Discord itself would refuse)."""
    perms = clicker.guild_permissions
    if action == "ban" and not is_admin(clicker):  # permanent: administrators only
        return "Only administrators can ban."
    if action in TIMED_ACTIONS and not perms.moderate_members:
        return "You need the Timeout Members permission."
    acts = action in (*TIMED_ACTIONS, "ban")
    if (
        acts
        and target is not None
        and (is_server_mod(target, config) or not outranks(clicker, target))
    ):
        return "You can't act on a member at or above your top role."
    return None


async def handle_report_action(
    interaction: discord.Interaction, action: str, report_id: int, user_id: int
) -> None:
    bot, guild, clicker = bot_of(interaction), interaction.guild, interaction.user
    config = bot.config
    if guild is None or not is_server_mod(clicker, config):
        await interaction.response.send_message("Only moderators can do that.", ephemeral=True)
        return
    if error := action_refusal(action, clicker, guild.get_member(user_id), config):
        await interaction.response.send_message(error, ephemeral=True)
        return
    status = STATUS_BY_ACTION[action]
    # Claim the report before acting: of two moderators clicking at once (say
    # Unmute and Ban), only one acts. A failed action releases it again.
    if not await claim(bot.db, report_id, status):
        await interaction.response.send_message("This report was already handled.", ephemeral=True)
        return
    quarantined = await quarantine.is_quarantined(bot.db, user_id)
    # Unmute/Ban end a quarantine; lifted before acting, so the timeout removal
    # isn't taken for a moderator's by-hand one (on_member_update)
    lifted = await quarantine.lift(bot.db, user_id) if action in ("unmute", "ban") else None
    try:
        error = await _apply_action(action, guild, user_id, clicker, config, quarantined)
    except discord.HTTPException as exc:
        error = f"Discord refused: {exc.text or exc}"
    if error:
        await set_status(bot.db, report_id, "open")
        if lifted:
            await quarantine.restore(bot.db, lifted)
        await interaction.response.send_message(error, ephemeral=True)
        return
    if action == "unmute" and isinstance(cog := bot.get_cog(COG_NAME), Moderation):
        cog.throttle.clear(user_id)
    if lifted:
        line = f"🔓 Quarantine of <@{user_id}> ended ({status}) by {clicker.mention}"
        record(bot, "quarantine", line, action="end", user_id=user_id, by=clicker.id)
    embeds = interaction.message.embeds if interaction.message else []
    if embeds:
        await interaction.response.edit_message(
            embed=handled_embed(embeds[0], status, clicker), view=None
        )
    else:
        await interaction.response.send_message(f"Report {status}.", ephemeral=True)


class Moderation(commands.Cog, name=COG_NAME):
    def __init__(self, bot: Vezina, wordlists: Wordlists | None = None) -> None:
        self.bot = bot
        self.detectors = build_detectors(
            bot.config.moderation, wordlists or Wordlists.load(bot.config.moderation.datasets_dir)
        )
        self.history = UserHistory()
        self.throttle = IncidentThrottle()
        self.index = MessageIndex()
        self.scanned: dict[int, int] = {}  # message id -> hash of the content last scanned
        self.last_ping: datetime | None = None
        self.fetcher = AttachmentFetcher()

    def reload_wordlists(self, wordlists: Wordlists | None = None) -> None:
        """Rebuild the detectors from the data files (after /wordlist add/remove)."""
        config = self.bot.config.moderation
        self.detectors = build_detectors(config, wordlists or Wordlists.load(config.datasets_dir))

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(ReportButton)
        self.prune.start()
        self.renew_quarantines.start()

    async def cog_unload(self) -> None:
        self.prune.cancel()
        self.renew_quarantines.cancel()
        self.bot.remove_dynamic_items(ReportButton)
        await self.fetcher.close()

    def first_scan(self, info: MessageInfo) -> bool:
        """Remember what was scanned per message; False if this exact content was
        already checked (Discord sends edits for link previews too)."""
        key = hash((info.content, info.attachment_filenames))
        if self.scanned.get(info.message_id) == key:
            return False
        self.scanned[info.message_id] = key
        while len(self.scanned) > SCANNED_MAX:
            self.scanned.pop(next(iter(self.scanned)))
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        author = message.author
        if author.bot or message.guild is None or not isinstance(author, discord.Member):
            return
        if getattr(message, "type", discord.MessageType.default) not in USER_MESSAGE_TYPES:
            return  # pins, thread notices, boosts: not something the member wrote
        if is_server_mod(author, self.bot.config):
            self.bot.dispatch(CLEAN_MESSAGE, message)
            return
        self.index.add(message.id, message.channel.id)
        info = to_message_info(message)
        self.first_scan(info)
        if kinds := await self.sniff_kinds(message_files(message)):
            info = replace(info, attachment_kinds=kinds)
        verdicts = evaluate(self.detectors, info, self.history)
        if not verdicts:
            self.bot.dispatch(CLEAN_MESSAGE, message)
            return
        planned = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        response = self.throttle.admit(author.id, planned, discord.utils.utcnow())
        await self.apply(message, verdicts, response)
        if response.severity is Severity.LOW and not response.delete_ids:
            # stays up, so still fixed; flagged: its report must keep pointing at it
            self.bot.dispatch(CLEAN_MESSAGE, message, flagged=True)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Re-check edited content: posting clean text and editing in a slur or a
        phishing link must not slip past the content detectors."""
        message = payload.message
        author = message.author
        if message.guild is None or author.bot or not isinstance(author, discord.Member):
            return
        if is_server_mod(author, self.bot.config):
            return
        info = to_message_info(message)
        if not self.first_scan(info):
            return
        verdicts = evaluate_edit(self.detectors, info)
        if not verdicts:
            return
        planned = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        response = self.throttle.admit(author.id, planned, discord.utils.utcnow())
        await self.apply(message, verdicts, response)

    async def sniff_kinds(self, files: list[Any]) -> tuple[str, ...]:
        """What each attachment really is (filetypes.sniff of its first bytes),
        "" when unknown; () when nothing was fetched. Files whose name already
        says program/archive aren't fetched: their name is enough."""
        urls = [None if is_dangerous_name(a.filename) else getattr(a, "url", None) for a in files]
        if not any(urls):
            return ()

        async def kind(url: str | None) -> str:
            head = await self.fetcher.head(url) if url else None
            return sniff(head) if head else ""

        results = await asyncio.gather(*map(kind, urls), return_exceptions=True)
        return tuple(r if isinstance(r, str) else "" for r in results)

    async def apply(
        self, message: discord.Message, verdicts: list[Verdict], response: Response
    ) -> None:
        """Timeout first (stops the spree), then keep evidence (quarantine), then
        delete, then report."""
        problems = []
        if response.should_timeout and isinstance(message.author, discord.Member):
            try:
                await message.author.timeout(
                    timedelta(minutes=response.timeout_minutes),
                    reason=clip(
                        "Vezina auto-moderation: " + "; ".join(response.reasons), REASON_MAX
                    ),
                )
            except discord.HTTPException as exc:
                log.warning("could not time out %s: %s", message.author, exc)
                problems.append("Timeout failed (missing permission?).")
        gathered = None
        if response.quarantine:  # download first: CDN links die with the messages
            gathered = await self.gather_evidence(message, response.delete_ids)
        await self.delete_messages(message, response.delete_ids)
        evidence = None
        if response.quarantine:  # encrypting is slow: only once the files are gone
            evidence = await self.pack_evidence(message, gathered)
            if evidence is None:
                problems.append("Could not keep the evidence (see the logs).")
        report_id = None
        if response.should_report:
            report_id = await self.post_report(message, verdicts, response, problems)
        if response.quarantine:
            await self.quarantine(message, response, report_id, evidence)
        if response.should_timeout:  # once per incident, not per message of a burst
            await self.notify(message, response)
        elif response.warn:
            await self.warn(message, response)

    async def warn(self, message: discord.Message, response: Response) -> None:
        """Tell the member why their message was removed, and about /feedback: by
        DM, else (DMs closed) a note in the channel that deletes itself."""
        if message.guild is None:
            return
        channel_name = getattr(message.channel, "mention", "a channel")
        text = warning_notice(message.guild.name, channel_name, response.detectors)
        try:
            await message.author.send(text)
            return
        except discord.HTTPException:
            pass
        try:
            await message.channel.send(
                f"{message.author.mention} {text}",
                delete_after=CHANNEL_WARNING_SECONDS,
                allowed_mentions=discord.AllowedMentions(users=[message.author]),
            )
        except discord.HTTPException:
            log.info("could not warn %s about a removed message", message.author.id)

    async def notify(self, message: discord.Message, response: Response) -> None:
        """Tell the member privately (DM) what Vezina did and about /feedback.
        Closed DMs are fine: the report still reaches the moderators."""
        if message.guild is None:
            return
        text = action_notice(
            message.guild.name,
            getattr(message.channel, "mention", "a channel"),
            response.detectors,
            response.timeout_minutes,
            len(response.delete_ids),
        )
        if text is None:
            return
        try:
            await message.author.send(text)
        except discord.HTTPException:
            log.info("could not DM %s about an auto-moderation action", message.author.id)

    async def delete_messages(self, message: discord.Message, ids: tuple[int, ...]) -> None:
        """Delete these messages and the link fixer's reposts/replies of them (an
        earlier message of a burst may already have been reposted)."""
        if message.guild is None:
            return
        targets = [(i, self.index.channel_of(i) or message.channel.id) for i in ids]
        targets += await linkfix_store.posts_for(self.bot.db, ids)
        for message_id, channel_id in targets:
            channel = message.guild.get_channel_or_thread(channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                continue
            try:
                await channel.get_partial_message(message_id).delete()
            except (discord.NotFound, discord.Forbidden):
                pass
            except discord.HTTPException as exc:
                log.warning("could not delete message %s: %s", message_id, exc)

    async def post_report(
        self,
        message: discord.Message,
        verdicts: list[Verdict],
        response: Response,
        problems: list[str],
    ) -> int | None:
        """Post the report to #mod-reports; returns its id (None: no channel)."""
        guild, author = message.guild, message.author
        if guild is None or response.severity is None:
            return None  # only guild messages are moderated; a report always has a severity
        channel = discord.utils.get(guild.text_channels, name=names.MOD_REPORTS)
        if channel is None:
            log.warning(
                "no #%s channel in %s; report for %s dropped", names.MOD_REPORTS, guild, author
            )
            return None
        content, mentions = None, discord.AllowedMentions.none()
        now = discord.utils.utcnow()
        # one @Moderator ping per PING_SPACING across all reports: N alt accounts
        # posting at once mustn't mean N pings (later reports still arrive).
        # A security alert always pings.
        recent_ping = self.last_ping is not None and now - self.last_ping < PING_SPACING
        if response.quarantine:
            content = f"🚨 **Security alert**: {author.mention} quarantined"
        if response.ping_moderators and (response.quarantine or not recent_ping):
            self.last_ping = now
            role = moderator_role(guild, self.bot.config)
            if role is None:
                log.warning(
                    "moderator role %r missing; report sent without ping",
                    self.bot.config.roles.moderator,
                )
            else:
                content = f"{role.mention} {content}" if content else role.mention
                mentions = discord.AllowedMentions(everyone=False, users=False, roles=[role])
        report_id = await create_report(
            self.bot.db, author.id, response.severity, "; ".join(response.reasons), message.id
        )
        # what was scanned: a forwarded message's text is in its snapshots, not content
        text = to_message_info(message).content
        embed = report_embed(
            author, verdicts, response, message.jump_url, text, report_id=report_id
        )
        if problems:
            embed.add_field(name="Problems", value="\n".join(problems), inline=False)
        try:
            await channel.send(
                content=content,
                embed=embed,
                allowed_mentions=mentions,
                view=report_view(response.severity, report_id, author.id),
            )
        except discord.HTTPException as exc:
            log.warning("could not post report #%s: %s", report_id, exc)
        return report_id

    async def _messages(self, message: discord.Message, ids: tuple[int, ...]) -> list[Any]:
        """`message` and the other messages named by `ids` that can still be
        read (the bot's message cache, else fetched), for evidence."""
        wanted = set(ids) - {message.id}
        found = {m.id: m for m in getattr(self.bot, "cached_messages", ()) if m.id in wanted}
        for message_id in sorted(wanted - found.keys()):
            channel_id = self.index.channel_of(message_id)
            if channel_id is None or message.guild is None:
                continue
            channel = message.guild.get_channel_or_thread(channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                continue
            with contextlib.suppress(discord.HTTPException):
                found[message_id] = await channel.fetch_message(message_id)
        return [message, *(found[i] for i in sorted(found))]

    async def gather_evidence(
        self, message: discord.Message, ids: tuple[int, ...]
    ) -> tuple[Any, int, list[str]] | None:
        """Download the files and gather the links of the messages about to be
        deleted (their CDN links die with them): (downloads, size limit, links).
        None if that failed."""
        if message.guild is None:
            return None
        try:
            messages = await self._messages(message, ids)
            files = [(a.filename, a.url, a.size) for m in messages for a in message_files(m)]
            links = [u for m in messages for u in extract_urls(to_message_info(m).content)]
            limit = message.guild.filesize_limit
            return await self.fetcher.download_all(files, keep=limit), limit, links
        except Exception:
            log.exception("could not collect quarantine evidence for %s", message.author.id)
            return None

    async def pack_evidence(
        self, message: discord.Message, gathered: tuple[Any, int, list[str]] | None
    ) -> Evidence | None:
        """The encrypted ZIP and listing (in a thread: ZipCrypto is pure Python)."""
        if gathered is None:
            return None
        try:
            return await asyncio.to_thread(build_evidence, *gathered)
        except Exception:
            log.exception("could not pack quarantine evidence for %s", message.author.id)
            return None

    async def quarantine(
        self,
        message: discord.Message,
        response: Response,
        report_id: int | None,
        evidence: Evidence | None,
    ) -> None:
        """Record the quarantine (renewed until a moderator ends it), post and
        save the evidence, log it."""
        author = message.author
        await quarantine.add(self.bot.db, author.id, report_id)
        path = None
        if evidence is not None and evidence.zip_bytes is not None:
            path = await self.save_evidence(author.id, report_id, evidence.zip_bytes)
        if evidence is not None:
            await self.post_evidence(message, report_id, evidence)
        line = f"🚨 {author.mention} quarantined: {', '.join(response.detectors)}"
        files = [*(evidence.stored if evidence else ()), *(evidence.left_out if evidence else ())]
        record(
            self.bot,
            "quarantine",
            line,
            action="start",
            user_id=author.id,
            report_id=report_id,
            detectors=response.detectors,
            reasons=response.reasons,
            message_ids=response.delete_ids,
            files=[{"name": f.name, "size": f.size, "sha256": f.sha256} for f in files],
            links=list(evidence.links) if evidence else [],
            evidence_path=str(path) if path else None,
        )

    async def save_evidence(
        self, user_id: int, report_id: int | None, zip_bytes: bytes
    ) -> str | None:
        directory = evidence_dir(self.bot.config)
        if directory is None:
            return None
        stamp = discord.utils.utcnow().strftime("%Y%m%dT%H%M%S")
        name = f"{stamp}-report{report_id or 0}-{user_id}.zip"
        try:
            return str(await asyncio.to_thread(save, directory, name, zip_bytes))
        except OSError as exc:
            log.warning("could not save quarantine evidence %s: %s", name, exc)
            return None

    async def post_evidence(
        self, message: discord.Message, report_id: int | None, evidence: Evidence
    ) -> None:
        """The ZIP, file hashes and defanged links, in #mod-reports after the report."""
        guild = message.guild
        channel = guild and discord.utils.get(guild.text_channels, name=names.MOD_REPORTS)
        empty = evidence.zip_bytes is None and not evidence.left_out and not evidence.links
        if not channel or empty:
            return
        text = evidence_text(report_id, evidence)
        files = []
        if len(text) > CONTENT_MAX:  # many links: the list goes in a text file
            files.append(discord.File(io.BytesIO(text.encode()), filename="evidence.txt"))
            text = text.split("\n", 1)[0] + " (list attached)"
        if evidence.zip_bytes is not None:
            name = f"evidence-{report_id or 0}.zip"
            files.append(discord.File(io.BytesIO(evidence.zip_bytes), filename=name))
        none = discord.AllowedMentions.none()
        try:
            await channel.send(text, files=files, allowed_mentions=none)
            return
        except discord.HTTPException as exc:
            log.warning("could not post quarantine evidence: %s", exc)
        try:  # e.g. the ZIP refused as too big: the hashes and links still go
            await channel.send(
                text[: CONTENT_MAX - 40] + "\n(files not attached)", allowed_mentions=none
            )
        except discord.HTTPException as exc:
            log.warning("could not post quarantine evidence text: %s", exc)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """A quarantined member who left and came back is muted again."""
        if member.bot or not await quarantine.is_quarantined(self.bot.db, member.id):
            return
        await self.renew(member)
        line = f"🚨 {member.mention} rejoined: still quarantined"
        record(self.bot, "quarantine", line, action="rejoin", user_id=member.id)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """A moderator lifting a quarantined member's timeout by hand ends the
        quarantine (otherwise the renewal would mute them again)."""
        if not before.is_timed_out() or after.is_timed_out():
            return
        if await quarantine.remove(self.bot.db, after.id):
            line = f"🔓 Quarantine of {after.mention} ended: timeout removed by hand"
            record(self.bot, "quarantine", line, action="end", user_id=after.id)

    async def renew(self, member: discord.Member) -> None:
        try:
            await member.timeout(
                timedelta(minutes=QUARANTINE_MINUTES),
                reason="Vezina quarantine: muted until a moderator acts on the report",
            )
        except discord.HTTPException as exc:
            log.warning("could not renew the quarantine of %s: %s", member.id, exc)

    @tasks.loop(hours=1)
    @survive
    async def renew_quarantines(self) -> None:
        """Keep quarantined members' timeouts from running out (28 days at most)."""
        guild = main_guild(self.bot)
        if guild is None:
            return
        now = discord.utils.utcnow()
        for user_id in sorted(await quarantine.quarantined_ids(self.bot.db)):
            member = guild.get_member(user_id)
            if member is not None and quarantine.needs_renewal(member.timed_out_until, now):
                await self.renew(member)

    @renew_quarantines.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    @survive
    async def prune(self) -> None:
        now = discord.utils.utcnow()
        self.history.prune(now)
        self.throttle.prune(now)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Moderation(bot))
