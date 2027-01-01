"""/gamesim: replay a real NHL game into the mods-only #game-sim channel,
registered only with `[bot] debug = true` (setup adds no cog otherwise).

Shows moderators what a game channel looks like: the pre-game embed, every
live event (same embeds, GIFs and siren as games.live_render via the Live
cog's rules; each period end with its card, games.card_posts) and the
end-of-game card (the summary embed if it can't be drawn), posted through a #game-sim webhook
`delay` seconds apart. Nothing touches the games table, so no real channels,
topics or archives are involved. One simulation runs at a time;
/gamesim clear wipes the channel between runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.games import card_posts, sim, store
from vezina.games.choices import game_choices_for
from vezina.games.events import PeriodEnd
from vezina.games.live_render import event_embed, period_end_image_embed
from vezina.games.period_card import PeriodCard
from vezina.games.render import pregame_post, season_matchup
from vezina.nhl.models import PlayByPlay, parse_goalies, parse_three_stars
from vezina.permissions import MODERATOR, moderator_only
from vezina.services import emojis
from vezina.services.gifs import default_for, media
from vezina.services.guild import live_text_channel
from vezina.services.replies import reply
from vezina.services.webhooks import channel_webhook, forget_channel_webhook, send_webhook
from vezina.teamgifs.store import event_gif

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
WEBHOOK_KEY = "game_sim_webhook_url"
REASON = "Vezina /gamesim"


async def default_game(db: Any) -> int | None:
    """The most recently started game the bot has seen finish."""
    row = await store.latest_in_states(db, store.FINISHED)
    return row.game_id if row else None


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

    @group.command(name="start", description="Replay a finished game in #game-sim")
    @app_commands.describe(
        game_id="NHL game id (default: the latest finished game; type a team to search)",
        delay="Seconds between events (default 3)",
    )
    @moderator_only()
    async def start(
        self,
        interaction: discord.Interaction,
        game_id: int | None = None,
        delay: app_commands.Range[float, 0, 30] = 3.0,
    ) -> None:
        if interaction.guild is None:  # guild_only group
            return
        channel = live_text_channel(interaction.guild, names.GAME_SIM)
        if channel is None:
            return await reply(interaction, f"#{names.GAME_SIM} doesn't exist; run /setup.")
        if self.task is not None and not self.task.done():
            return await reply(interaction, "A simulation is already running: /gamesim stop.")
        game_id = game_id or await default_game(self.bot.db)
        if game_id is None:
            return await reply(interaction, "No finished game yet; pass a game_id.")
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
        return await game_choices_for(self.bot.db, current)

    @group.command(name="stop", description="Stop the running simulation")
    @moderator_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        if self.task is None or self.task.done():
            return await reply(interaction, "No simulation is running.")
        self.task.cancel()
        await reply(interaction, "Simulation stopped.")

    @group.command(name="clear", description="Delete every message in #game-sim")
    @moderator_only()
    async def clear(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:  # guild_only group
            return
        channel = live_text_channel(interaction.guild, names.GAME_SIM)
        if channel is None:
            return await reply(interaction, f"#{names.GAME_SIM} doesn't exist; run /setup.")
        if self.task is not None and not self.task.done():
            return await reply(interaction, "A simulation is running: /gamesim stop first.")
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
            await forget_channel_webhook(self.bot.db, WEBHOOK_KEY)
            log.warning("sim webhook gone")
        except Exception:
            log.exception("simulation of %s failed", pbp.game_id)

    async def play(self, channel: Any, pbp: PlayByPlay, delay: float) -> None:
        nhl, db = self.bot.nhl, self.bot.db
        away, home = pbp.away.abbrev, pbp.home.abbrev
        events = sim.script(pbp)
        url = await self.webhook(channel)
        siren = emojis.siren(channel.guild)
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
        invite = card_posts.invite(self.bot)
        embed, image = await asyncio.to_thread(
            pregame_post, away, home, start, rows, landing, invite
        )
        await send_webhook(self.bot, url, embed=embed, file=image)
        for event in events:
            if isinstance(event, PeriodEnd) and event.ends_game:
                continue  # the game summary below takes its place, as live
            await asyncio.sleep(delay)
            image, file = media(await event_gif(db, event), default_for(event.key))
            embed = event_embed(event, image, siren)
            if isinstance(event, PeriodEnd):  # a replayed game's shift charts are complete
                now = discord.utils.utcnow()
                card = await card_posts.build_period_card(self.bot, pbp.game_id, event, now)
                if card is not None and card.ice is not None:  # never an incomplete card
                    file = await self.card_file(card)
                    if file is not None:
                        embed = period_end_image_embed(event, card_posts.period_image_url())
            await send_webhook(self.bot, url, embed=embed, file=file)

        boxscore = await self.fetch(nhl.boxscore, pbp.game_id)
        stars = parse_three_stars(landing) if landing else []
        goalies = parse_goalies(boxscore) if boxscore else []
        card, gaps, file = None, ("the boxscore",), None
        if boxscore is not None:
            card, gaps = await card_posts.build_final_card(
                self.bot, pbp.game_id, stars, goalies, boxscore
            )
        if card is not None and not gaps:
            file = await card_posts.final_card_file(card)
        await asyncio.sleep(delay)
        if card is not None and file is not None:
            await send_webhook(self.bot, url, embed=card_posts.final_embed(card), file=file)
            await channel.send("🧪 Simulation finished.")
        else:  # as live: never an incomplete summary (the note is for the moderators)
            why = ", ".join(gaps) or "the image couldn't be drawn"
            await channel.send(f"🧪 Simulation finished (no game summary: missing {why}).")

    async def card_file(self, card: PeriodCard) -> discord.File | None:
        try:
            return await card_posts.period_card_file(card, self.bot)
        except Exception:
            log.exception("sim: end-of-period card failed; posting the text")
            return None

    async def fetch[T](self, call: Callable[..., Awaitable[T]], *args: Any) -> T | None:
        """NHL data for the sim; None when unavailable (that part is left out)."""
        try:
            return await call(*args)
        except httpx.HTTPError as exc:
            log.warning("sim: %s unavailable: %s", getattr(call, "__name__", call), exc)
            return None


async def setup(bot: Vezina) -> None:
    if bot.config.bot.debug:
        await bot.add_cog(GameSim(bot))
