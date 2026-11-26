"""Game channels: open a text + voice channel before puck drop, archive after.

Two loops share one lock so state changes never interleave:
- `schedule_loop` (every `games.schedule_poll_seconds`): fetch the week's
  schedule, upsert it and advance every active game with `next_action`.
- `live_loop` (every `games.live_poll_seconds`): fetch play-by-play for games
  that have started and hand it to `live_handlers`, then advance the game
  (this is how FINAL is detected promptly).

Hook for live game events: append an `async def handler(row, pbp)` to
`cog.live_handlers` (`bot.get_cog("Games")`). It is called each live tick for
every game with open channels whose play-by-play is live or final, before the
game is marked final. Handlers run under the lock: they must not call back into
this cog. Post with vezina.services.webhooks.send_webhook(bot, row.webhook_url, ...).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.games import store
from vezina.games.choices import suggest_games
from vezina.games.lifecycle import (
    Action,
    Archive,
    MarkFinal,
    MarkLive,
    OpenChannels,
    State,
    next_action,
)
from vezina.games.render import pregame_post
from vezina.games.store import GameRow
from vezina.nhl.models import FINAL_STATES, LIVE_STATES, PlayByPlay, ScheduledGame
from vezina.services.archive import archive_channel
from vezina.services.webhooks import DEFAULT_USERNAME, delete_webhook, send_webhook

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.live import Live

log = logging.getLogger(__name__)
REASON = "Vezina: game channels"
MAX_STEPS = 4  # scheduled -> open -> live -> final -> archived in one pass at most
# Final games keep being polled (slowly) until archived: the NHL adds late
# assists and scoring changes, and the game-end play can land after "final".
FINAL_POLL = timedelta(seconds=60)

LiveHandler = Callable[[GameRow, PlayByPlay], Awaitable[None]]


class Games(commands.Cog):
    game = app_commands.Group(
        name="game",
        description="Game channel tools (moderators)",
        default_permissions=discord.Permissions(manage_channels=True),
        guild_only=True,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.lock = asyncio.Lock()
        self.live_handlers: list[LiveHandler] = []
        self.final_polled: dict[int, datetime] = {}  # game_id -> last poll while final

    async def cog_load(self) -> None:
        cfg = self.bot.config.games
        self.schedule_loop.change_interval(seconds=cfg.schedule_poll_seconds)
        self.live_loop.change_interval(seconds=cfg.live_poll_seconds)
        self.schedule_loop.start()
        self.live_loop.start()

    async def cog_unload(self) -> None:
        self.schedule_loop.cancel()
        self.live_loop.cancel()

    # ---- loops -------------------------------------------------------------

    @tasks.loop(seconds=60)
    async def schedule_loop(self) -> None:
        try:
            await self.schedule_tick()
        except Exception:
            log.exception("game schedule tick failed")

    @tasks.loop(seconds=5)
    async def live_loop(self) -> None:
        try:
            await self.live_tick()
        except Exception:
            log.exception("game live tick failed")

    @schedule_loop.before_loop
    @live_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def schedule_tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        by_id: dict[int, ScheduledGame] = {}
        for game in await self.bot.nhl.schedule():
            by_id[game.id] = game
            if not game.postponed:
                await store.upsert(self.bot.db, game)
        async with self.lock:
            for row in await store.list_active(self.bot.db):
                game = by_id.get(row.game_id)
                api_state = game.state if game else None
                postponed = game.postponed if game else False
                await self._advance_safely(row, api_state, now, postponed=postponed)

    async def live_tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        async with self.lock:
            rows = await store.list_active(self.bot.db)
            active = {row.game_id for row in rows}
            self.final_polled = {g: t for g, t in self.final_polled.items() if g in active}
            for row in rows:
                started = row.state == State.OPEN and now >= row.start_utc
                if row.state == State.FINAL:
                    last = self.final_polled.get(row.game_id)
                    if last is not None and now - last < FINAL_POLL:
                        continue
                elif row.state != State.LIVE and not started:
                    continue
                self.final_polled[row.game_id] = now  # so the first final poll waits too
                try:
                    pbp = await self.bot.nhl.play_by_play(row.game_id)
                except Exception:
                    log.exception("play-by-play fetch failed for game %s", row.game_id)
                    continue
                if pbp.state in LIVE_STATES | FINAL_STATES:
                    await self._run_live_handlers(row, pbp)
                await self._advance_safely(row, pbp.state, now)

    async def _run_live_handlers(self, row: GameRow, pbp: PlayByPlay) -> None:
        for handler in self.live_handlers:
            try:
                await handler(row, pbp)
            except Exception:
                log.exception("live handler %r failed for game %s", handler, row.game_id)

    # ---- lifecycle -----------------------------------------------------------

    def guild(self) -> discord.Guild | None:
        gid = self.bot.config.bot.guild_id
        if gid:
            return self.bot.get_guild(gid)
        return self.bot.guilds[0] if self.bot.guilds else None

    async def _advance_safely(
        self, row: GameRow, api_state: str | None, now: datetime, *, postponed: bool = False
    ) -> None:
        try:
            await self.advance(row, api_state, now, postponed=postponed)
        except Exception:
            log.exception("advancing game %s failed", row.game_id)

    async def advance(
        self, row: GameRow, api_state: str | None, now: datetime, *, postponed: bool = False
    ) -> GameRow:
        """Apply `next_action` repeatedly until nothing is due. Caller holds the lock."""
        cfg = self.bot.config.games
        for _ in range(MAX_STEPS):
            action = next_action(
                row.state, api_state, row.start_utc, row.final_at, now, cfg, postponed=postponed
            )
            if action is None:
                break
            await self.apply(row, action, now)
            fresh = await store.get(self.bot.db, row.game_id)
            if fresh is None:  # games rows are never deleted
                break
            row = fresh
        return row

    async def apply(self, row: GameRow, action: Action, now: datetime) -> None:
        db = self.bot.db
        log.info("game %s (%s@%s): %s", row.game_id, row.away, row.home, type(action).__name__)
        match action:
            case OpenChannels():
                await self.open_channels(row)
                await store.update(db, row.game_id, state=State.OPEN)
            case MarkLive():
                await store.update(db, row.game_id, state=State.LIVE)
            case MarkFinal():
                await store.update(db, row.game_id, state=State.FINAL, final_at=now)
            case Archive():
                await self.archive_game(row)
                await store.mark_archived(db, row.game_id)
                self.forget_live(row.game_id)

    async def open_channels(self, row: GameRow) -> None:
        """Create (or reuse) the game's channels and webhook, then post pre-game stats.

        Ids are stored as soon as each object exists, so a failure part-way is
        resumed on the next tick instead of creating duplicates.
        """
        guild = self.guild()
        if guild is None:
            raise RuntimeError("bot is not in the configured guild")
        category = discord.utils.get(guild.categories, name=names.GAMES)
        if category is None:
            raise RuntimeError(f"category {names.GAMES!r} missing; run /setup")
        name = names.game_channel(row.away, row.home)
        db = self.bot.db

        existing = _existing(guild, row.text_channel_id)
        text = existing if isinstance(existing, discord.TextChannel) else None
        text = text or await guild.create_text_channel(  # a text channel: it gets the webhook
            name,
            category=category,
            overwrites=category.overwrites,
            topic=f"{row.away} at {row.home}",
            reason=REASON,
        )
        voice = _existing(guild, row.voice_channel_id) or await guild.create_voice_channel(
            name, category=category, overwrites=category.overwrites, reason=REASON
        )
        await store.update(db, row.game_id, text_channel_id=text.id, voice_channel_id=voice.id)

        url = row.webhook_url
        if url is None:
            webhook = await text.create_webhook(name=DEFAULT_USERNAME, reason=REASON)
            url = webhook.url
            await store.update(db, row.game_id, webhook_url=url)
        embed, image = await self.pregame(row)
        await send_webhook(self.bot, url, embed=embed, file=image)

    async def pregame(self, row: GameRow) -> tuple[discord.Embed, discord.File | None]:
        """Pre-game post (stats drawn as an image, games.brief); missing
        standings or landing data are left out."""
        try:
            standings = {s.abbrev: s for s in await self.bot.nhl.standings()}
        except Exception:
            log.warning("standings unavailable for game %s", row.game_id, exc_info=True)
            standings = {}
        try:
            landing = await self.bot.nhl.landing(row.game_id)
        except Exception:
            log.warning("landing unavailable for game %s", row.game_id, exc_info=True)
            landing = None
        # drawing the image takes ~0.1 s of CPU: keep it off the event loop
        return await asyncio.to_thread(
            pregame_post, row.away, row.home, row.start_utc, standings, landing
        )

    async def archive_game(self, row: GameRow) -> None:
        """Remove the webhook and archive both channels (services.archive keeps the text
        channel in Archive and deletes the voice channel, which has no history)."""
        if row.webhook_url:
            await delete_webhook(self.bot, row.webhook_url, reason=REASON)
        guild = self.guild()
        if guild is None:
            return
        for channel_id in (row.text_channel_id, row.voice_channel_id):
            channel = _existing(guild, channel_id)
            if channel is not None:
                await archive_channel(
                    guild,
                    channel,
                    self.bot.db,
                    config=self.bot.config,
                    reason=f"{REASON} (game {row.game_id} over)",
                )

    def forget_live(self, game_id: int) -> None:
        """Drop the Live cog's in-memory state of a game (topic, VC status,
        pending goal overturns), so a reopened game starts fresh."""
        live = cast("Live | None", self.bot.get_cog("Live"))
        if live is not None:
            live.forget(game_id)

    # ---- commands ------------------------------------------------------------

    async def force_open(self, game_id: int, now: datetime | None = None) -> str:
        """Open channels for a game right now, whatever its start time (debug aid)."""
        now = now or datetime.now(UTC)
        db = self.bot.db
        async with self.lock:
            row = await store.get(db, game_id)
            if row is None:
                await store.upsert(db, ScheduledGame.from_api(await self.bot.nhl.landing(game_id)))
            elif row.state == State.ARCHIVED:
                await store.reset_for_reopen(db, game_id)
                self.forget_live(game_id)
            elif row.state != State.SCHEDULED:
                return f"Game {game_id} is already {row.state}."
            row = await store.get(db, game_id)
            if row is None:  # just upserted above
                raise RuntimeError(f"game {game_id} missing after upsert")
            await self.apply(row, OpenChannels(), now)
        return f"Opened #{names.game_channel(row.away, row.home)} for game {game_id}."

    @game.command(name="open", description="Force-create the channels for a game now")
    @app_commands.describe(game_id="NHL game id, e.g. 2026020373 (type a team to search)")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def game_open(self, interaction: discord.Interaction, game_id: int) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            message = await self.force_open(game_id)
        except Exception as exc:
            log.exception("/game open %s failed", game_id)
            message = f"Could not open game {game_id} ({type(exc).__name__}); see the bot log."
        await interaction.followup.send(message, ephemeral=True)

    @game_open.autocomplete("game_id")
    async def game_open_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        found = await suggest_games(self.bot.db, current, datetime.now(UTC), finished=False)
        return [app_commands.Choice(name=label, value=gid) for label, gid in found]


def _existing(guild: discord.Guild, channel_id: int | None) -> discord.abc.GuildChannel | None:
    return guild.get_channel(channel_id) if channel_id else None


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Games(bot))
