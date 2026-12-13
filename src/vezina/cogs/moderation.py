"""Moderation cog: run detectors on every message and act on the verdicts.

SECURITY: quarantine (mute until a moderator acts), delete, urgent @mention.
HIGH: mute (timeout) the author, delete the offending messages, and post a
report to #mod-reports that @mentions the moderator role. WARN: delete the
message, warn the member (DM, else a short self-deleting note in the channel)
and post a report with no mentions. LOW: post a report with no mentions; the
message stays up and still reaches the link fixer (`CLEAN_MESSAGE`, flagged).
Reports carry persistent buttons (DynamicItem, so they work after a restart)
letting a moderator unmute, keep muted, mute, dismiss or ban.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.bot import bot_of
from vezina.linkfix import store as linkfix_store
from vezina.moderation.actions import IncidentThrottle, MessageIndex, Response, plan_response
from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    build_detectors,
    evaluate,
    evaluate_edit,
)
from vezina.moderation.notice import action_notice, warning_notice
from vezina.moderation.reports import (
    STATUS_BY_ACTION,
    claim,
    create_report,
    handled_embed,
    report_embed,
    set_status,
)
from vezina.moderation.wordlists import Wordlists
from vezina.permissions import is_admin, is_server_mod, moderator_role, outranks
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


def to_message_info(message: discord.Message) -> MessageInfo:
    """Forwarded messages carry their text and files in snapshots, not content."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    content = "\n".join([message.content, *(s.content for s in snapshots if s.content)])
    files = [*message.attachments, *(a for s in snapshots for a in s.attachments)]
    return MessageInfo(
        message_id=message.id,
        author_id=message.author.id,
        channel_id=message.channel.id,
        content=content.strip("\n"),
        attachment_filenames=tuple(a.filename for a in files),
        created_at=message.created_at,
        account_created_at=message.author.created_at,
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
    action: str, guild: discord.Guild, user_id: int, clicker: Any, config: Any
) -> str | None:
    """Do what the button says. Returns an error message for the clicker, or None."""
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
            "keep": timedelta(hours=config.moderation.keep_muted_hours),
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
    try:
        error = await _apply_action(action, guild, user_id, clicker, config)
    except discord.HTTPException as exc:
        error = f"Discord refused: {exc.text or exc}"
    if error:
        await set_status(bot.db, report_id, "open")
        await interaction.response.send_message(error, ephemeral=True)
        return
    if action == "unmute" and isinstance(cog := bot.get_cog(COG_NAME), Moderation):
        cog.throttle.clear(user_id)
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

    def reload_wordlists(self, wordlists: Wordlists | None = None) -> None:
        """Rebuild the detectors from the data files (after /wordlist add/remove)."""
        config = self.bot.config.moderation
        self.detectors = build_detectors(config, wordlists or Wordlists.load(config.datasets_dir))

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(ReportButton)
        self.prune.start()

    async def cog_unload(self) -> None:
        self.prune.cancel()
        self.bot.remove_dynamic_items(ReportButton)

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

    async def apply(
        self, message: discord.Message, verdicts: list[Verdict], response: Response
    ) -> None:
        """Timeout first (stops the spree), then delete, then report."""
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
        await self.delete_messages(message, response.delete_ids)
        if response.should_report:
            await self.post_report(message, verdicts, response, problems)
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
    ) -> None:
        guild, author = message.guild, message.author
        if guild is None or response.severity is None:
            return  # only guild messages are moderated; a report always has a severity
        channel = discord.utils.get(guild.text_channels, name=names.MOD_REPORTS)
        if channel is None:
            log.warning(
                "no #%s channel in %s; report for %s dropped", names.MOD_REPORTS, guild, author
            )
            return
        content, mentions = None, discord.AllowedMentions.none()
        now = discord.utils.utcnow()
        # one @Moderator ping per PING_SPACING across all reports: N alt accounts
        # posting at once mustn't mean N pings (later reports still arrive)
        recent_ping = self.last_ping is not None and now - self.last_ping < PING_SPACING
        if response.ping_moderators and not recent_ping:
            self.last_ping = now
            role = moderator_role(guild, self.bot.config)
            if role is None:
                log.warning(
                    "moderator role %r missing; report sent without ping",
                    self.bot.config.roles.moderator,
                )
            else:
                content = role.mention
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

    @tasks.loop(minutes=5)
    @survive
    async def prune(self) -> None:
        now = discord.utils.utcnow()
        self.history.prune(now)
        self.throttle.prune(now)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Moderation(bot))
