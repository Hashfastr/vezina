"""Game channels: open a text channel before puck drop, archive after.

Two loops share one lock so state changes never interleave:
- `schedule_loop` (every `games.schedule_poll_seconds`): fetch the week's
  schedule (plus yesterday's when a late game may have crossed midnight
  Eastern, see `previous_schedule_day`), upsert it and advance every active
  game with `next_action`.
- `live_loop` (every `games.live_poll_seconds`): fetch play-by-play for games
  that have started and hand it to the Live cog, then advance the game
  (this is how FINAL is detected promptly). Every due game's feed is fetched
  at once, outside the lock and without retries (the next poll, seconds later,
  is the retry), so a slow or failing NHL API holds up neither the other games
  nor `schedule_loop`; each game is then handled under the lock, a failure
  logged and skipped for that game only.

A game going final dispatches GAME_FINAL ("game_final", the game id): the
parlays cog grades the bets on it.

Live game events: each live tick calls `Live.handle(row, pbp)` (cogs.live) for
every game with open channels whose play-by-play is live or final, before the
game is marked final. It runs under the lock: it must not call back into this
cog, except `replace_webhook` (it doesn't take the lock).

Games no longer get a voice channel. One left from before (games.voice_channel_id)
is deleted when the bot starts (`remove_voice_channels`) or with the game's archive.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord
import httpx
from discord.ext import commands, tasks

from vezina import names
from vezina.games import card_posts, store
from vezina.games.lifecycle import (
    Action,
    Archive,
    MarkFinal,
    MarkLive,
    OpenChannels,
    State,
    merge_schedules,
    next_action,
    previous_schedule_day,
)
from vezina.games.render import pregame_post
from vezina.games.store import GameRow
from vezina.nhl.models import FINAL_STATES, LIVE_STATES, PlayByPlay, ScheduledGame
from vezina.services.archive import archive_channel
from vezina.services.cogs import loaded_cog
from vezina.services.guild import main_guild
from vezina.services.loops import survive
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

# dispatched with the game id when a game goes final (listeners: on_game_final)
GAME_FINAL = "game_final"


class Games(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.lock = asyncio.Lock()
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
    @survive
    async def schedule_loop(self) -> None:
        await self.schedule_tick()

    @tasks.loop(seconds=5)
    @survive
    async def live_loop(self) -> None:
        await self.live_tick()

    @schedule_loop.before_loop
    @live_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.remove_voice_channels()

    async def remove_voice_channels(self) -> None:
        """Delete the voice channels games used to get and clear their ids (the
        columns stay). One that fails stays stored: the next start or the game's
        archive tries again."""
        guild = main_guild(self.bot)
        if guild is None:
            return
        async with self.lock:
            for row in await store.with_voice_channel(self.bot.db):
                try:
                    channel = _existing(guild, row.voice_channel_id)
                    if channel is not None:
                        await archive_channel(
                            guild,
                            channel,
                            self.bot.db,
                            config=self.bot.config,
                            reason=f"{REASON} (games have no voice channel any more)",
                        )
                    await store.update(self.bot.db, row.game_id, voice_channel_id=None)
                except Exception:
                    log.exception("removing the voice channel of game %s failed", row.game_id)

    async def schedule_tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        today = await self.bot.nhl.schedule()
        earlier: list[ScheduledGame] = []
        stored = await store.list_active(self.bot.db)
        day = previous_schedule_day(now, stored, {game.id for game in today})
        if day is not None:  # a late game past midnight Eastern may be listed only there
            try:
                earlier = await self.bot.nhl.schedule(day)
            except Exception:
                log.warning("schedule for %s unavailable; using today's only", day, exc_info=True)
        by_id = merge_schedules(earlier, today)  # today's data wins
        for game in by_id.values():
            if not game.postponed:
                await store.upsert(self.bot.db, game)
        async with self.lock:
            for row in await store.list_active(self.bot.db):
                game = by_id.get(row.game_id)
                api_state = game.state if game else None
                postponed = game.postponed if game else False
                await self._advance_safely(row, api_state, now, postponed=postponed)

    async def live_tick(self, now: datetime | None = None) -> None:
        """Poll every game due (see the module docstring): fetch the feeds
        concurrently, outside the lock, then handle each game under it."""
        now = now or datetime.now(UTC)
        rows = await store.list_active(self.bot.db)
        active = {row.game_id for row in rows}
        self.final_polled = {g: t for g, t in self.final_polled.items() if g in active}
        due = [row for row in rows if self._poll_due(row, now)]
        if not due:
            return
        feeds = await asyncio.gather(
            *(self.bot.nhl.play_by_play(row.game_id, retries=0) for row in due),
            return_exceptions=True,
        )
        async with self.lock:
            for polled, pbp in zip(due, feeds, strict=True):
                if isinstance(pbp, httpx.HTTPError):  # repr: a timeout's str() is empty
                    log.warning("play-by-play for game %s unavailable: %r", polled.game_id, pbp)
                    continue
                if isinstance(pbp, BaseException):
                    log.error("play-by-play fetch failed for game %s", polled.game_id, exc_info=pbp)
                    continue
                # re-read under the lock: schedule_tick may have moved the game on
                # (archived it) while the feeds were being fetched
                row = await store.get(self.bot.db, polled.game_id)
                if row is None or row.state == State.ARCHIVED:
                    continue
                if pbp.state in LIVE_STATES | FINAL_STATES:
                    await self._handle_live(row, pbp)
                await self._advance_safely(row, pbp.state, now)

    def _poll_due(self, row: GameRow, now: datetime) -> bool:
        """Whether a live tick polls the game: live, or open past its puck drop, or
        final and last polled FINAL_POLL ago (noted here: the first final poll waits too)."""
        started = row.state == State.OPEN and now >= row.start_utc
        if row.state == State.FINAL:
            last = self.final_polled.get(row.game_id)
            if last is not None and now - last < FINAL_POLL:
                return False
        elif row.state != State.LIVE and not started:
            return False
        self.final_polled[row.game_id] = now
        return True

    async def _handle_live(self, row: GameRow, pbp: PlayByPlay) -> None:
        live = self.live()
        if live is None:
            return
        try:
            await live.handle(row, pbp)
        except Exception:
            log.exception("live events of game %s failed", row.game_id)

    # ---- lifecycle -----------------------------------------------------------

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
                row.state,
                api_state,
                row.start_utc,
                row.final_at,
                now,
                cfg,
                postponed=postponed,
                summary_pending=not row.summary_posted and row.webhook_url is not None,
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
                self.bot.dispatch(GAME_FINAL, row.game_id)  # parlays grade its legs
            case Archive():
                await self.archive_game(row)
                await store.mark_archived(db, row.game_id)
                self.forget_live(row.game_id)

    async def open_channels(self, row: GameRow) -> None:
        """Create (or reuse) the game's text channel and webhook, then post pre-game stats.

        Ids are stored as soon as each object exists, so a failure part-way is
        resumed on the next tick instead of creating duplicates. A pre-game post
        Discord rejects outright is skipped rather than retried forever (it would
        keep the game from opening); a gone webhook is replaced next tick.
        """
        guild = main_guild(self.bot)
        if guild is None:
            raise RuntimeError("bot is not in the configured guild")
        category = discord.utils.get(guild.categories, name=names.GAMES)
        if category is None:
            raise RuntimeError(f"category {names.GAMES!r} missing; run /setup")
        name = names.game_channel(row.away, row.home)
        db = self.bot.db

        url = row.webhook_url
        existing = _existing(guild, row.text_channel_id)
        text = existing if isinstance(existing, discord.TextChannel) else None
        if text is None:  # a text channel: it gets the webhook
            text = await guild.create_text_channel(
                name,
                category=category,
                overwrites=category.overwrites,
                topic=f"{row.away} at {row.home}",
                reason=REASON,
            )
            url = None  # a stored webhook belonged to a channel that is gone
            await store.update(db, row.game_id, text_channel_id=text.id, webhook_url=None)

        if url is None:
            url = await self.create_webhook(row.game_id, text)
        embed, image = await self.pregame(row)
        try:
            await send_webhook(self.bot, url, embed=embed, file=image)
        except discord.NotFound:
            await store.update(db, row.game_id, webhook_url=None)  # deleted: make a new one
            raise
        except discord.HTTPException as exc:
            if exc.status >= 500:
                raise  # Discord trouble: retried next tick
            log.warning("pre-game post for game %s rejected, skipped: %s", row.game_id, exc)

    async def create_webhook(self, game_id: int, text: discord.TextChannel) -> str:
        """Make the game's webhook on its text channel and store its URL."""
        url = (await text.create_webhook(name=DEFAULT_USERNAME, reason=REASON)).url
        await store.update(self.bot.db, game_id, webhook_url=url)
        return url

    async def replace_webhook(self, row: GameRow) -> str | None:
        """A new webhook for an opened game whose webhook was deleted (Live calls this
        mid-game, under the lock: it doesn't take it). If the text channel is gone
        too, the webhook URL is cleared, which stops live posts for the game, and
        None returned. Other failures raise and keep the stale URL, so the next
        post's NotFound tries again."""
        guild = main_guild(self.bot)
        if guild is None:
            raise RuntimeError("bot is not in the configured guild")
        text = _existing(guild, row.text_channel_id)
        if isinstance(text, discord.TextChannel):
            try:
                return await self.create_webhook(row.game_id, text)
            except discord.NotFound:
                pass  # deleted, and the cache hasn't caught up yet
        log.warning("text channel of game %s is gone; no more live posts", row.game_id)
        await store.update(self.bot.db, row.game_id, webhook_url=None)
        return None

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
        invite = card_posts.invite(self.bot)
        return await asyncio.to_thread(
            pregame_post, row.away, row.home, row.start_utc, standings, landing, invite
        )

    async def archive_game(self, row: GameRow) -> None:
        """Remove the webhook and archive the text channel into Archive; a voice channel
        left from before games lost theirs is deleted (services.archive: no history)."""
        if row.webhook_url:
            await delete_webhook(self.bot, row.webhook_url, reason=REASON)
        if row.text_channel_id is None and row.voice_channel_id is None:
            return  # never opened (missed, or postponed before opening)
        guild = main_guild(self.bot)
        if guild is None:  # retried next tick, rather than leaving the channels behind
            raise RuntimeError("bot is not in the configured guild")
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

    def live(self) -> Live | None:
        """The Live cog, if loaded."""
        live: Live | None = loaded_cog(self.bot, "Live")
        return live

    def forget_live(self, game_id: int) -> None:
        """Drop the Live cog's in-memory state of a game (topic, pending goal
        overturns), so a reopened game starts fresh."""
        live = self.live()
        if live is not None:
            live.forget(game_id)


def _existing(guild: discord.Guild, channel_id: int | None) -> discord.abc.GuildChannel | None:
    return guild.get_channel(channel_id) if channel_id else None


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Games(bot))
