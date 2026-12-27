"""Report buttons: persistent (DynamicItem, so they work after a restart),
letting a moderator unmute, keep muted, mute, dismiss or ban the reported
member (the click is answered at once, the report updated once the action is
done). The bot acts with its own permissions, so the clicker's are checked
(`action_refusal`).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import discord

from vezina.bot import bot_of
from vezina.cogs.moderation.base import COG_NAME
from vezina.moderation import quarantine
from vezina.moderation.actions import QUARANTINE_MINUTES, keeps_longer_timeout
from vezina.moderation.detectors import Severity
from vezina.moderation.reports import STATUS_BY_ACTION, claim, handled_embed, set_status
from vezina.modlog import record
from vezina.permissions import is_admin, is_server_mod, outranks
from vezina.services.cogs import loaded_cog

if TYPE_CHECKING:
    from vezina.cogs.moderation import Moderation

log = logging.getLogger(__name__)
# action -> (label, style); custom_id is "mod:<action>:<report_id>:<user_id>".
BUTTONS = {
    "unmute": ("Unmute", discord.ButtonStyle.success),
    "keep": ("Keep muted", discord.ButtonStyle.secondary),
    "mute": ("Mute", discord.ButtonStyle.primary),
    "dismiss": ("Dismiss", discord.ButtonStyle.secondary),
    "ban": ("Ban", discord.ButtonStyle.danger),
}
HIGH_BUTTONS = ("unmute", "keep", "ban")
LOW_BUTTONS = ("mute", "dismiss", "ban")


class ReportButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"mod:(?P<action>{'|'.join(BUTTONS)}):(?P<report_id>\d+):(?P<user_id>\d+)",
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
    Keep muted on a quarantined member keeps the quarantine's long timeout;
    Mute or Keep muted never cuts a longer timeout short (a quarantine's)."""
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
        now = discord.utils.utcnow()
        if until is not None and keeps_longer_timeout(member.timed_out_until, until, now):
            return None  # already muted for longer: kept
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
    # Acting can outlast Discord's 3 s to answer a click (Ban deletes a link
    # flooder's unchecked posts): answered now, the outcome told afterwards
    try:
        await interaction.response.defer()
    except discord.HTTPException as exc:
        log.warning("report #%s: could not answer the click: %s", report_id, exc)
        await set_status(bot.db, report_id, "open")  # the click expired: not acted on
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
        await interaction.followup.send(error, ephemeral=True)
        return
    if lifted:
        line = f"🔓 Quarantine of <@{user_id}> ended ({status}) by {clicker.mention}"
        record(bot, "quarantine", line, action="end", user_id=user_id, by=clicker.id)
    embeds = interaction.message.embeds if interaction.message else []
    try:
        if embeds:
            await interaction.edit_original_response(
                embed=handled_embed(embeds[0], status, clicker), view=None
            )
        else:
            await interaction.followup.send(f"Report {status}.", ephemeral=True)
    except discord.HTTPException as exc:
        log.warning("report #%s %s, but its message wasn't updated: %s", report_id, status, exc)
    cog: Moderation | None = loaded_cog(bot, COG_NAME)
    if cog is not None:
        await cog.handled(action, user_id)  # after the answer: Ban's clean-up is slow
