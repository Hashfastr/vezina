"""Standings cog: keep one message in #standings showing every division.

The message id lives in db kv `standings:message` as "channel_id:message_id";
it is edited in place and reposted if missing or deleted.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.cogs.team_actions import main_guild
from vezina.games.standings import render_standings
from vezina.services.emojis import team_emoji
from vezina.services.loops import survive

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
KV_KEY = "standings:message"


async def _edit_stored(channel: Any, stored: str | None, embeds: list[discord.Embed]) -> bool:
    """Edit the stored message if it is in `channel` and still exists."""
    if not stored:
        return False
    channel_id, message_id = (int(x) for x in stored.split(":"))
    if channel_id != channel.id:
        return False
    try:
        await channel.get_partial_message(message_id).edit(embeds=embeds)
    except discord.NotFound:
        return False
    return True


async def refresh_standings(bot: Any, guild: discord.Guild) -> bool:
    """Fetch standings and update (or post) the guild's standings message.

    Returns False when the guild has no #standings channel. httpx errors propagate.
    """
    channel = discord.utils.get(guild.text_channels, name=names.STANDINGS)
    if channel is None:
        return False
    rows = await bot.nhl.standings()
    embeds = render_standings(rows, partial(team_emoji, guild), updated=datetime.now(UTC))
    if not await _edit_stored(channel, await bot.db.kv_get(KV_KEY), embeds):
        message = await channel.send(embeds=embeds)
        await bot.db.kv_set(KV_KEY, f"{channel.id}:{message.id}")
    return True


async def standings_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: post or refresh the standings message once."""
    try:
        posted = await refresh_standings(bot, guild)
    except httpx.HTTPError as exc:
        return f"Standings skipped: {exc}"
    return "Standings refreshed." if posted else None


class Standings(commands.Cog):
    setup_steps = ((30, standings_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="standings",
        description="League standings",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.refresh_loop.change_interval(minutes=self.bot.config.standings.refresh_minutes)
        self.refresh_loop.start()

    async def cog_unload(self) -> None:
        self.refresh_loop.cancel()

    @tasks.loop(minutes=10)
    @survive
    async def refresh_loop(self) -> None:
        guild = main_guild(self.bot)
        if guild is not None:
            try:
                await refresh_standings(self.bot, guild)
            except (httpx.HTTPError, discord.HTTPException) as exc:
                log.warning("standings refresh failed in %s: %s", guild.name, exc)
            except Exception:
                log.exception("standings refresh failed in %s", guild.name)

    @refresh_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @group.command(name="refresh", description="Refresh the standings message now")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def refresh(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:  # guild_only group
            return
        await interaction.response.defer(ephemeral=True)
        try:
            posted = await refresh_standings(self.bot, interaction.guild)
        except httpx.HTTPError as exc:
            await interaction.followup.send(f"NHL API error: {exc}", ephemeral=True)
            return
        text = "Standings refreshed." if posted else f"No #{names.STANDINGS} channel found."
        await interaction.followup.send(text, ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Standings(bot))
