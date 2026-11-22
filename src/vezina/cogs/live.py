"""Live game events: post goals, power plays, period ends and the result.

Registers `handle` on the Games cog's `live_handlers` (in cog_load if Games is
already loaded, else on_ready; registration is idempotent). Each live tick it
posts the events since `games.last_sort_order` through the game's webhook, with
the team's approved GIF (team_gifs) or the configured placeholder.

`last_sort_order` is saved after every successful post, so a crash or failed
post re-posts at most one event and never skips one. Runs under the Games lock:
never call back into the Games cog from here.
"""

from __future__ import annotations

import logging

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina.db import Database
from vezina.games.events import Plan, latest_gif, plan
from vezina.games.live_render import catch_up_embed, event_embed, status_embed
from vezina.games.store import GameRow
from vezina.nhl.models import PlayByPlay
from vezina.services.webhooks import send_webhook

log = logging.getLogger(__name__)


async def save_sort_order(db: Database, game_id: int, sort_order: int) -> None:
    await db.execute(
        "UPDATE games SET last_sort_order = ? WHERE game_id = ?", (sort_order, game_id)
    )


async def game_for_channel(db: Database, channel_id: int) -> int | None:
    """The game whose text channel this is, if any."""
    row = await db.fetchone("SELECT game_id FROM games WHERE text_channel_id = ?", (channel_id,))
    return row["game_id"] if row else None


class Live(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.register()

    async def cog_unload(self) -> None:
        games = self.bot.get_cog("Games")
        if games is not None and self.handle in games.live_handlers:
            games.live_handlers.remove(self.handle)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self.register()

    @app_commands.command(name="period", description="Current period, clock and score of a game")
    @app_commands.describe(game_id="NHL game id; defaults to this game channel's game")
    @app_commands.guild_only()
    async def period(self, interaction: discord.Interaction, game_id: int | None = None) -> None:
        game_id = game_id or await game_for_channel(self.bot.db, interaction.channel_id)
        if game_id is None:
            await interaction.response.send_message(
                "Run this in a game channel, or pass a `game_id`.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            pbp = await self.bot.nhl.play_by_play(game_id)
        except httpx.HTTPError as exc:
            log.warning("period lookup for %s failed: %s", game_id, exc)
            await interaction.followup.send("Couldn't reach the NHL API, try again shortly.")
            return
        await interaction.followup.send(embed=status_embed(pbp))

    def register(self) -> bool:
        """Add `handle` to the Games cog once; False if Games is not loaded yet."""
        games = self.bot.get_cog("Games")
        if games is None:
            return False
        if self.handle not in games.live_handlers:
            games.live_handlers.append(self.handle)
        return True

    async def handle(self, row: GameRow, pbp: PlayByPlay) -> None:
        if not row.webhook_url:
            return
        todo = plan(pbp, row.last_sort_order)
        if todo.through > row.last_sort_order:
            await self.post(row, todo)

    async def post(self, row: GameRow, todo: Plan) -> None:
        """Post the plan in order; stop (without advancing) at the first failure."""
        db, url = self.bot.db, row.webhook_url
        placeholder = self.bot.config.games.placeholder_gif
        try:
            if todo.catch_up is not None:
                await send_webhook(self.bot, url, embed=catch_up_embed(todo.catch_up))
            for event in todo.events:
                gif = await latest_gif(db, event.team, event.key, placeholder)
                await send_webhook(self.bot, url, embed=event_embed(event, gif))
                await save_sort_order(db, row.game_id, event.sort_order)
        except Exception:
            log.exception("posting live events for game %s failed", row.game_id)
            return
        await save_sort_order(db, row.game_id, todo.through)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Live(bot))
