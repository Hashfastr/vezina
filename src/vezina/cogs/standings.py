"""Standings cog: keep one message in #standings showing every division.

The standings are drawn as one image (games.standings_image), regenerated and
swapped into the message on every refresh. The message id lives in db kv
`standings:message` as "channel_id:message_id"; it is edited in place and
reposted if missing or deleted. If drawing fails, the per-division text embeds
are posted instead.
"""

from __future__ import annotations

import asyncio
import io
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
from vezina.games import standings_image
from vezina.games.render import LOGO_DIR
from vezina.games.standings import render_standings
from vezina.nhl.models import StandingRow
from vezina.services.emojis import team_emoji
from vezina.services.loops import survive

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
KV_KEY = "standings:message"


async def _edit_stored(
    channel: Any, stored: str | None, embeds: list[discord.Embed], png: bytes | None
) -> bool:
    """Edit the stored message if it is in `channel` and still exists; the image
    (if any) replaces the message's attachments."""
    if not stored:
        return False
    channel_id, message_id = (int(x) for x in stored.split(":"))
    if channel_id != channel.id:
        return False
    files = [_file(png)] if png is not None else []
    try:
        await channel.get_partial_message(message_id).edit(embeds=embeds, attachments=files)
    except discord.NotFound:
        return False
    return True


def _file(png: bytes) -> discord.File:
    return discord.File(io.BytesIO(png), filename=standings_image.FILENAME)


def image_embed(updated: datetime) -> discord.Embed:
    embed = discord.Embed(title="NHL Standings", colour=0x4B5260, timestamp=updated)
    embed.set_image(url=f"attachment://{standings_image.FILENAME}")
    embed.set_footer(text="Updated")
    return embed


async def draw(rows: list[StandingRow]) -> bytes | None:
    """The standings image, drawn off the event loop; None if drawing fails."""
    try:
        return await asyncio.to_thread(standings_image.render, rows, LOGO_DIR)
    except Exception:
        log.exception("standings image failed; posting text embeds")
        return None


async def refresh_standings(bot: Any, guild: discord.Guild) -> bool:
    """Fetch standings and update (or post) the guild's standings message,
    redrawing the image every time.

    Returns False when the guild has no #standings channel. httpx errors propagate.
    """
    channel = discord.utils.get(guild.text_channels, name=names.STANDINGS)
    if channel is None:
        return False
    rows = await bot.nhl.standings()
    updated = datetime.now(UTC)
    png = await draw(rows)
    if png is not None:
        embeds = [image_embed(updated)]
    else:
        embeds = render_standings(rows, partial(team_emoji, guild), updated=updated)
    if not await _edit_stored(channel, await bot.db.kv_get(KV_KEY), embeds, png):
        if png is not None:
            message = await channel.send(embeds=embeds, file=_file(png))
        else:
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
