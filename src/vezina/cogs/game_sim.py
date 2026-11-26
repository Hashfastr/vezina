"""/gamesim: replay a real NHL game into the mods-only #game-sim channel.

Shows moderators what a game channel looks like: the pre-game embed, every
live event (same embeds, GIFs and siren as games.live_render via the Live
cog's rules) and the post-game summary, posted through a #game-sim webhook
`delay` seconds apart. Nothing touches the games table, so no real channels,
statuses or archives are involved. One simulation runs at a time;
/gamesim clear wipes the channel between runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.cogs.teammods import is_server_mod
from vezina.games import sim
from vezina.games.choices import suggest_games
from vezina.games.events import GIF_EVENT_KEYS, latest_gif
from vezina.games.live_render import event_embed
from vezina.games.postgame import postgame_embed
from vezina.games.render import pregame_post, season_matchup
from vezina.nhl.models import PlayByPlay, parse_goalies, parse_three_stars
from vezina.permissions import MODERATOR
from vezina.services import emojis
from vezina.services.gifs import media
from vezina.services.webhooks import channel_webhook, send_webhook

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
WEBHOOK_KEY = "game_sim_webhook_url"
REASON = "Vezina /gamesim"


async def default_game(db: Any) -> int | None:
    """The most recently started game the bot has seen finish."""
    row = await db.fetchone(
        "SELECT game_id FROM games WHERE state IN ('final', 'archived') "
        "ORDER BY start_utc DESC LIMIT 1"
    )
    return row["game_id"] if row else None


class GameSim(commands.Cog):
    group = app_commands.Group(
        name="gamesim",
        description="Moderator game simulation in #game-sim",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.task: asyncio.Task | None = None

    async def cog_unload(self) -> None:
        if self.task is not None:
            self.task.cancel()

    async def reply(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="start", description="Replay a finished game in #game-sim")
    @app_commands.describe(
        game_id="NHL game id (default: the latest finished game; type a team to search)",
        delay="Seconds between events (default 3)",
    )
    async def start(
        self,
        interaction: discord.Interaction,
        game_id: int | None = None,
        delay: app_commands.Range[float, 0, 30] = 3.0,
    ) -> None:
        if not is_server_mod(interaction.user, self.bot.config):
            return await self.reply(interaction, "Only server moderators can run simulations.")
        if interaction.guild is None:  # guild_only group
            return
        channel = discord.utils.get(interaction.guild.text_channels, name=names.GAME_SIM)
        if channel is None:
            return await self.reply(interaction, f"#{names.GAME_SIM} doesn't exist; run /setup.")
        if self.task is not None and not self.task.done():
            return await self.reply(interaction, "A simulation is already running: /gamesim stop.")
        game_id = game_id or await default_game(self.bot.db)
        if game_id is None:
            return await self.reply(interaction, "No finished game yet; pass a game_id.")
        await interaction.response.defer(ephemeral=True)
        try:
            pbp = await self.bot.nhl.play_by_play(game_id)
        except httpx.HTTPError as exc:
            log.warning("sim: play-by-play for %s failed: %s", game_id, exc)
            await interaction.followup.send("Couldn't load that game from the NHL API.")
            return
        if not pbp.plays:
            await interaction.followup.send("That game has no plays yet.")
            return
        self.task = asyncio.create_task(self.run(channel, pbp, delay))
        await interaction.followup.send(
            f"Simulating {pbp.away.abbrev} at {pbp.home.abbrev} in {channel.mention}."
        )

    @start.autocomplete("game_id")
    async def start_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        found = await suggest_games(self.bot.db, current, datetime.now(UTC), finished=True)
        return [app_commands.Choice(name=label, value=gid) for label, gid in found]

    @group.command(name="stop", description="Stop the running simulation")
    async def stop(self, interaction: discord.Interaction) -> None:
        if not is_server_mod(interaction.user, self.bot.config):
            return await self.reply(interaction, "Only server moderators can run simulations.")
        if self.task is None or self.task.done():
            return await self.reply(interaction, "No simulation is running.")
        self.task.cancel()
        await self.reply(interaction, "Simulation stopped.")

    @group.command(name="clear", description="Delete every message in #game-sim")
    async def clear(self, interaction: discord.Interaction) -> None:
        if not is_server_mod(interaction.user, self.bot.config):
            return await self.reply(interaction, "Only server moderators can clear #game-sim.")
        if interaction.guild is None:  # guild_only group
            return
        channel = discord.utils.get(interaction.guild.text_channels, name=names.GAME_SIM)
        if channel is None:
            return await self.reply(interaction, f"#{names.GAME_SIM} doesn't exist; run /setup.")
        if self.task is not None and not self.task.done():
            return await self.reply(interaction, "A simulation is running: /gamesim stop first.")
        await interaction.response.defer(ephemeral=True)
        try:
            # purge bulk-deletes recent messages and falls back to one-by-one past 14 days
            deleted = await channel.purge(limit=None, reason=REASON)
        except discord.HTTPException as exc:
            log.warning("sim: clearing #%s failed: %s", names.GAME_SIM, exc)
            await interaction.followup.send(f"Couldn't clear {channel.mention}: {exc}")
            return
        await interaction.followup.send(f"Cleared {len(deleted)} messages from {channel.mention}.")

    async def webhook(self, channel: Any) -> str:
        return await channel_webhook(self.bot.db, WEBHOOK_KEY, channel, REASON)

    async def run(self, channel: Any, pbp: PlayByPlay, delay: float) -> None:
        try:
            await self.play(channel, pbp, delay)
        except asyncio.CancelledError:
            with contextlib.suppress(discord.HTTPException):
                await channel.send("🧪 Simulation stopped.")
            raise
        except discord.NotFound:  # webhook deleted: forget it, next run makes a new one
            await self.bot.db.kv_set(WEBHOOK_KEY, "")
            log.warning("sim webhook gone")
        except Exception:
            log.exception("simulation of %s failed", pbp.game_id)

    async def play(self, channel: Any, pbp: PlayByPlay, delay: float) -> None:
        nhl, db = self.bot.nhl, self.bot.db
        away, home = pbp.away.abbrev, pbp.home.abbrev
        events = sim.script(pbp)
        url = await self.webhook(channel)
        siren = emojis.siren(channel.guild)
        placeholder = self.bot.config.games.placeholder_gif
        await channel.send(sim.banner(away, home, pbp.game_id, len(events)))

        landing = await self.fetch(nhl.landing, pbp.game_id)
        if landing is not None and not landing.get("matchup"):
            # final games have no pre-game matchup any more: use season leaders
            away_stats = await self.fetch(nhl.club_stats, away)
            home_stats = await self.fetch(nhl.club_stats, home)
            if away_stats and home_stats:
                landing = {**landing, "matchup": season_matchup(away_stats, home_stats)}
        standings = await self.fetch(nhl.standings)
        rows = {s.abbrev: s for s in standings or ()}
        start = pbp.start_utc or discord.utils.utcnow()
        embed, image = await asyncio.to_thread(pregame_post, away, home, start, rows, landing)
        await send_webhook(self.bot, url, embed=embed, file=image)
        for event in events:
            await asyncio.sleep(delay)
            gif = None
            if event.key in GIF_EVENT_KEYS:
                gif = await latest_gif(db, event.team, event.key, placeholder)
            image, file = media(gif)
            await send_webhook(self.bot, url, embed=event_embed(event, image, siren), file=file)

        boxscore = await self.fetch(nhl.boxscore, pbp.game_id)
        stars = parse_three_stars(landing) if landing else []
        goalies = parse_goalies(boxscore) if boxscore else []
        await asyncio.sleep(delay)
        await send_webhook(self.bot, url, embed=postgame_embed(away, home, stars, goalies))
        await channel.send("🧪 Simulation finished.")

    async def fetch(self, call: Any, *args: Any) -> Any:
        """NHL data for the sim; None when unavailable (that part is left out)."""
        try:
            return await call(*args)
        except httpx.HTTPError as exc:
            log.warning("sim: %s unavailable: %s", getattr(call, "__name__", call), exc)
            return None


async def setup(bot: Vezina) -> None:
    await bot.add_cog(GameSim(bot))
