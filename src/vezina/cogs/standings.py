"""Standings cog: keep one message in #standings showing every division.

The standings are drawn as one image per division (games.standings_image).
The message id lives in db kv `standings:message` as "channel_id:message_id";
it is edited in place and reposted if missing or deleted. If drawing fails, the
per-division text embeds are posted instead.

Each refresh fingerprints the standings (services.render_state, kv
`standings:drawn`) and only re-uploads the images when they changed, or when
the drawing is older than REDRAW_AFTER. /setup checks the message still exists
instead of redrawing it; /refresh and /standings refresh always redraw. The
footer timestamp is when the images were drawn: unchanged standings keep it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import logging
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.games import standings_image
from vezina.games.render import LOGO_DIR
from vezina.games.standings import render_standings
from vezina.nhl.models import StandingRow
from vezina.permissions import MODERATOR, moderator_only
from vezina.services import render_state
from vezina.services.emojis import team_emoji
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.refs import format_ref, message_in

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
KV_KEY = "standings:message"
STATE_KEY = "standings:drawn"  # render_state of the message's images
REDRAW_AFTER = timedelta(hours=6)  # redraw unchanged standings this often anyway
Outcome = Literal["drawn", "unchanged"]
Images = list[tuple[str, bytes]]  # (division, png)
FOOTER = "Standings as of"  # + the drawing's timestamp
# the loop, /standings refresh, /refresh and /setup refresh one at a time, so
# two of them can't both post a new message
_lock = asyncio.Lock()


def _stored_message_id(channel: Any, stored: str | None) -> int | None:
    """The stored message's id if it was posted in `channel`, else None (also
    for a malformed value: a new message is posted and stored)."""
    return message_in(stored, channel.id)


async def _edit_stored(
    channel: Any, message_id: int | None, embeds: list[discord.Embed], images: Images
) -> bool:
    """Edit message `message_id` in `channel` if it still exists; the images
    replace the message's attachments."""
    if message_id is None:
        return False
    try:
        await channel.get_partial_message(message_id).edit(
            embeds=embeds, attachments=_files(images)
        )
    except discord.NotFound:
        return False
    return True


def _files(images: Images) -> list[discord.File]:
    return [
        discord.File(io.BytesIO(png), filename=standings_image.filename(d)) for d, png in images
    ]


def image_embeds(images: Images, updated: datetime) -> list[discord.Embed]:
    """One embed per division image (a message carries up to 10); the last one
    carries the time the standings were drawn."""
    embeds = []
    for division, _png in images:
        embed = discord.Embed(colour=0x4B5260)
        embed.set_image(url=f"attachment://{standings_image.filename(division)}")
        embeds.append(embed)
    if embeds:
        embeds[-1].timestamp = updated
        embeds[-1].set_footer(text=FOOTER)
    return embeds


async def draw(rows: list[StandingRow]) -> Images | None:
    """The division images, drawn off the event loop; None if drawing fails."""
    try:
        return await asyncio.to_thread(standings_image.render, rows, LOGO_DIR)
    except Exception:
        log.exception("standings images failed; posting text embeds")
        return None


def standings_fingerprint(rows: list[StandingRow]) -> str:
    return render_state.fingerprint([dataclasses.asdict(r) for r in rows])


async def _stored_exists(channel: Any, message_id: int) -> bool:
    """True if message `message_id` in `channel` still exists."""
    try:
        await channel.fetch_message(message_id)
    except discord.NotFound:
        return False
    return True


async def refresh_standings(
    bot: Any,
    guild: discord.Guild,
    force: bool = False,
    verify: bool = False,
    rows: list[StandingRow] | None = None,
    notify: bool = True,
) -> Outcome | None:
    """Update (or post) the guild's standings message from `rows` (fetched if
    not given).

    With `notify`, `standings_updated` is dispatched first (the stocks game
    reprices teams from these rows), even if there is no #standings channel.
    The images are redrawn only when the standings changed since the last
    drawing or it is older than REDRAW_AFTER, unless `force`. With `verify`
    (/setup), an unchanged message is checked to still exist and reposted if
    not. Returns None when the guild has no #standings channel, else whether
    the message was "drawn" or left "unchanged". httpx errors propagate.
    """
    channel = discord.utils.get(guild.text_channels, name=names.STANDINGS)
    if channel is None and not notify:
        return None
    if rows is None:
        fetched: list[StandingRow] = await bot.nhl.standings()
        rows = fetched
    dispatch = getattr(bot, "dispatch", None)
    if notify and dispatch is not None:
        dispatch("standings_updated", rows)
    if channel is None:
        return None
    async with _lock:
        return await _update(bot, guild, channel, rows, force, verify)


async def _update(
    bot: Any, guild: discord.Guild, channel: Any, rows: list[StandingRow], force: bool, verify: bool
) -> Outcome:
    updated = datetime.now(UTC)
    message_id = _stored_message_id(channel, await bot.db.kv_get(KV_KEY))
    fp = standings_fingerprint(rows)
    if (
        not force
        and message_id is not None
        and await render_state.is_current(bot.db, STATE_KEY, fp, updated, REDRAW_AFTER)
        and (not verify or await _stored_exists(channel, message_id))
    ):
        return "unchanged"
    images = await draw(rows)
    if images:
        embeds = image_embeds(images, updated)
    else:
        images = []
        embeds = render_standings(rows, partial(team_emoji, guild), updated=updated) or [
            discord.Embed(title="NHL Standings", description="No standings yet.")
        ]
    if not await _edit_stored(channel, message_id, embeds, images):
        if images:
            message = await channel.send(embeds=embeds, files=_files(images))
        else:
            message = await channel.send(embeds=embeds)
        await bot.db.kv_set(KV_KEY, format_ref(channel.id, message.id))
    if images:
        await render_state.mark_drawn(bot.db, STATE_KEY, fp, updated)
    else:  # text fallback: try the images again next refresh
        await render_state.forget(bot.db, STATE_KEY)
    return "drawn"


async def standings_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: post or refresh the standings message once."""
    try:
        outcome = await refresh_standings(bot, guild, verify=True)
    except httpx.HTTPError as exc:
        return f"Standings skipped: {exc}"
    return "Standings refreshed." if outcome == "drawn" else None


class Standings(commands.Cog):
    setup_steps = ((30, standings_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="standings",
        description="League standings",
        guild_only=True,
        default_permissions=MODERATOR,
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
    @moderator_only()
    async def refresh(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:  # guild_only group
            return
        await interaction.response.defer(ephemeral=True)
        try:
            posted = await refresh_standings(self.bot, interaction.guild, force=True)
        except httpx.HTTPError as exc:
            await interaction.followup.send(f"NHL API error: {exc}", ephemeral=True)
            return
        text = "Standings refreshed." if posted else f"No #{names.STANDINGS} channel found."
        await interaction.followup.send(text, ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Standings(bot))
