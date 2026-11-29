"""Archive cog: /archive command and periodic pruning of the Archive category."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina.layout.spec import build_spec
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.archive import ArchiveIt, Relocate, archive_channel, prune_archive
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.text import REASON_MAX, clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)


def describe(decision: object, channel_name: str) -> str:
    if isinstance(decision, Relocate):
        return f"Moved #{channel_name} back to {decision.category}."
    if isinstance(decision, ArchiveIt):
        return f"Archived #{channel_name} (moderators only)."
    return f"Deleted voice channel {channel_name}."


class Archive(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.prune.start()

    async def cog_unload(self) -> None:
        self.prune.cancel()

    @app_commands.command(name="archive", description="Archive a channel (moderators only).")
    @app_commands.describe(channel="Channel to archive", reason="Why it is being archived")
    @app_commands.default_permissions(MODERATOR)
    @moderator_only()
    @app_commands.guild_only()
    async def archive(
        self, interaction: discord.Interaction, channel: discord.TextChannel, reason: str
    ) -> None:
        guild = interaction.guild
        if guild is None:  # guild_only
            return
        await interaction.response.defer(ephemeral=True)
        decision = await archive_channel(
            guild,
            channel,
            self.bot.db,
            config=self.bot.config,
            spec=build_spec(self.bot.config),
            # Discord caps audit-log reasons at 512 characters (services.text)
            reason=clip(f"{reason} (by {interaction.user})", REASON_MAX),
        )
        await interaction.followup.send(describe(decision, channel.name), ephemeral=True)

    @tasks.loop(hours=6)
    @survive
    async def prune(self) -> None:
        # archive rows aren't per guild: pruning from any other guild would drop
        # rows of channels it can't see
        guild = main_guild(self.bot)
        if guild is None:
            return
        pruned = await prune_archive(
            guild, self.bot.db, retain_days=self.bot.config.archive.retain_days
        )
        if pruned:
            log.info("pruned %d archived channels in %s", len(pruned), guild.name)

    @prune.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Archive(bot))
