"""/report: report a member to the moderators (vezina.moderation.member_reports).

Anyone but an exiled member may use it, in any channel. A member may send
REPORT_LIMIT reports per REPORT_WINDOW (in memory; a refused or undelivered
report isn't counted). The report reaches #mod-reports without pinging anyone,
and the moderation journal gets a record of it (no #mod-log line: #mod-reports
has it). The activity log names the command without its options
(cogs.activity OPTIONLESS_COMMANDS).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.moderation import member_reports
from vezina.moderation.member_reports import REPORT_LIMIT, REPORT_WINDOW, TEXT_MAX
from vezina.modlog import record
from vezina.services.cooldowns import Cooldown
from vezina.services.guild import live_text_channel
from vezina.services.text import NO_PINGS
from vezina.web import links

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)


class MemberReports(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.cooldown = Cooldown(REPORT_WINDOW, uses=REPORT_LIMIT)

    @app_commands.command(name="report", description="Report a member to the moderators")
    @app_commands.describe(
        user="The member to report", message="What happened (only the moderators see it)"
    )
    @app_commands.guild_only()
    async def report(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        message: app_commands.Range[str, None, TEXT_MAX] | None = None,
    ) -> None:
        reporter = interaction.user
        bot_id = self.bot.user.id if self.bot.user else None
        if refused := member_reports.refusal(reporter.id, user.id, bot_id):
            await interaction.response.send_message(refused, ephemeral=True)
            return
        if wait := self.cooldown.wait(reporter.id, datetime.now(UTC)):
            await interaction.response.send_message(
                member_reports.too_many_text(wait), ephemeral=True
            )
            return
        # posting to #mod-reports may wait out its rate limit: past the 3 s
        # interaction deadline an undeferred answer fails (and gets re-reported)
        await interaction.response.defer(ephemeral=True)
        text = links.mask_tokens(message, self.bot.config.web.public_url) if message else None
        if not await self.deliver(interaction, user, text):
            self.cooldown.forget(reporter.id)
            await interaction.followup.send(member_reports.FAILED, ephemeral=True)
            return
        await interaction.followup.send(member_reports.SENT, ephemeral=True)

    async def deliver(
        self, interaction: discord.Interaction, reported: discord.abc.User, text: str | None
    ) -> bool:
        """Post the report to #mod-reports and journal it; False if it couldn't be posted."""
        guild, reporter, channel = interaction.guild, interaction.user, interaction.channel
        reports = live_text_channel(guild, names.MOD_REPORTS) if guild else None
        if reports is None or channel is None:
            log.warning("no #%s channel; a member report was dropped", names.MOD_REPORTS)
            return False
        jump_url = member_reports.latest_message_url(channel)
        embed = member_reports.member_report_embed(
            reporter, reported, f"<#{channel.id}>", jump_url, text
        )
        try:
            await reports.send(embed=embed, allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.warning("member report not posted: %s", exc)
            return False
        record(
            self.bot,
            "member_report",
            user_id=reported.id,
            by=reporter.id,
            channel_id=channel.id,
            text=text,
        )
        return True


async def setup(bot: Vezina) -> None:
    await bot.add_cog(MemberReports(bot))
