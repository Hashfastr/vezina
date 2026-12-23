"""Upcoming NHL games as Discord guild scheduled events (see games.sched_events).

Two loops share one lock:
- `sync_loop` (every `games.events_sync_minutes`): fetch the schedule for the
  next `games.events_days` days and the guild's events, and create, edit or
  delete events so they match (`sched_events.plan`). Per run: one schedule
  call per 7 days from today (Eastern) through the window's last day (three
  for 14 days: today plus 14 days is 15 days) and one event list. The lock
  is taken per create, not across them: up to MAX_CREATES rate-limited
  creates mustn't hold up the quick pass.
- `quick_loop` (every minute, no NHL calls): start events at puck drop, so
  Discord shows them live, push back the end of a game still on (Discord
  documents that an external event is set COMPLETED at its scheduled end
  time), and delete a game's event as soon as its channels are archived (the
  games table and the channel cache say so).

The bot needs Manage Events (and Create Events); without it the loops log
once and skip until it is granted.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.games import event_store
from vezina.games.lifecycle import EASTERN, State, merge_schedules
from vezina.games.sched_events import (
    GAME_LENGTH,
    LIVE_STATUSES,
    EventSpec,
    Plan,
    Tracked,
    adoptions,
    due_extensions,
    due_starts,
    game_done,
    plan,
)
from vezina.games.store import GameRow, rescheduled
from vezina.modlog import record
from vezina.nhl.models import ScheduledGame
from vezina.services.guild import main_guild
from vezina.services.loops import survive

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina: NHL game events"
SCHEDULE_WEEK = 7  # days one /schedule/<date> call returns


class Blocked(Exception):
    """Discord refused (403): stop this run, the bot lacks Manage Events."""


class GameEvents(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.lock = asyncio.Lock()
        self.forbidden_logged = False
        # tracked upcoming games the last schedule didn't list (Plan.missing)
        self.missing: set[int] = set()

    async def cog_load(self) -> None:
        cfg = self.bot.config.games
        if not cfg.events_enabled:
            log.info("game events are off ([games] events_enabled)")
            return
        self.sync_loop.change_interval(minutes=cfg.events_sync_minutes)
        self.sync_loop.start()
        self.quick_loop.start()

    async def cog_unload(self) -> None:
        self.sync_loop.cancel()
        self.quick_loop.cancel()

    # ---- loops -------------------------------------------------------------

    @tasks.loop(minutes=15)
    @survive
    async def sync_loop(self) -> None:
        await self.sync()

    @tasks.loop(seconds=60)
    @survive
    async def quick_loop(self) -> None:
        await self.quick()

    @sync_loop.before_loop
    @quick_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ---- sync ----------------------------------------------------------------

    async def fetch_schedule(self, now: datetime) -> dict[int, ScheduledGame]:
        """Every game the NHL lists from today (Eastern) for `events_days` days.
        Raises if any week is unavailable: nothing is planned then (a week that
        comes back empty is caught by `plan`'s `missing`)."""
        today = now.astimezone(EASTERN).date()
        weeks = math.ceil((self.bot.config.games.events_days + 1) / SCHEDULE_WEEK)
        schedules = [
            await self.bot.nhl.schedule(today + timedelta(days=SCHEDULE_WEEK * i))
            for i in range(weeks)
        ]
        return merge_schedules(*schedules)

    async def sync(self, now: datetime | None = None) -> Plan | None:
        """Reconcile the guild's game events with the schedule; returns the plan
        applied (None if nothing could be planned)."""
        now = now or datetime.now(UTC)
        guild = main_guild(self.bot)
        if guild is None:
            return None
        try:
            schedule = await self.fetch_schedule(now)
        except Exception:
            log.warning("NHL schedule unavailable; game events not synced", exc_info=True)
            return None
        async with self.lock:
            try:
                events = {e.id: e for e in await guild.fetch_scheduled_events()}
            except discord.Forbidden:
                self._forbidden("list")
                return None
            db = self.bot.db
            tracked = await event_store.all_tracked(db)
            if await self.adopt(guild, schedule, tracked, events):
                tracked = await event_store.all_tracked(db)
            rows = await event_store.game_rows(db, {*schedule, *(t.game_id for t in tracked)})
            done = _game_status(guild, rows, schedule, _event_starts(tracked))
            cfg = self.bot.config.games
            todo = plan(
                now=now,
                days=cfg.events_days,
                schedule=schedule,
                tracked=tracked,
                events={eid: e.status.value for eid, e in events.items()},
                done=done,
                missing=self.missing,
                reserve=cfg.events_reserve,
            )
            self.missing = set(todo.missing)
            try:
                await self.apply(guild, todo, events)
            except Blocked:
                return todo
        for create in todo.creates:
            async with self.lock:
                try:
                    await self.create(guild, create.spec)
                except Blocked:
                    return todo
        if todo.waiting:
            log.info("game events: %s game(s) wait for a free event slot", todo.waiting)
        return todo

    async def adopt(
        self,
        guild: discord.Guild,
        schedule: Mapping[int, ScheduledGame],
        tracked: list[Tracked],
        events: Mapping[int, discord.ScheduledEvent],
    ) -> bool:
        """Track the bot's own events no row tracks (made, but the row failed to
        save) that match a listed game (`sched_events.adoptions`), as what they
        say now: the plan then edits them if needed. True if any was."""
        me = guild.me
        ours = {t.event_id for t in tracked}
        untracked = {
            eid: (e.name, e.start_time)
            for eid, e in events.items()
            if me is not None
            and e.creator_id == me.id
            and eid not in ours
            and e.status.value in LIVE_STATUSES
        }
        adopted = adoptions(schedule, tracked, untracked)
        for game_id, event_id in adopted.items():
            e = events[event_id]
            end = e.end_time or e.start_time + GAME_LENGTH
            says = EventSpec(
                game_id, e.name, e.description or "", e.location or "", e.start_time, end
            )
            await event_store.save(self.bot.db, event_id, says)
            log.info("game %s: untracked event %s adopted", game_id, event_id)
        return bool(adopted)

    async def apply(
        self,
        guild: discord.Guild,
        todo: Plan,
        events: Mapping[int, discord.ScheduledEvent],
    ) -> None:
        """Carry out a plan but its creates (`create`, called after: slots are
        freed before they are used). One event failing is logged and skipped;
        a 403 stops the run (Blocked)."""
        db = self.bot.db
        for dismiss in todo.dismisses:
            await event_store.dismiss(db, dismiss.game_id)
            if dismiss.by_hand:
                record(
                    self.bot,
                    "game_event_dismissed",
                    f"📅 Game event for NHL game {dismiss.game_id} was removed by hand; "
                    "the bot won't put it back",
                    game_id=dismiss.game_id,
                    event_id=dismiss.event_id,
                )
        for delete in todo.deletes:
            event = events.get(delete.event_id)
            if event is not None and not await self._try(
                f"delete event of game {delete.game_id}",
                event.delete(reason=f"{REASON} ({delete.reason})"),
            ):
                continue
            log.info("game %s: event deleted (%s)", delete.game_id, delete.reason)
            if delete.forget:
                await event_store.forget(db, [delete.game_id])
        await event_store.forget(db, todo.forget)
        for update in todo.updates:
            event = events.get(update.event_id)
            if event is None:
                continue
            spec = update.spec
            times: dict[str, Any] = (
                {"start_time": spec.start, "end_time": spec.end} if update.move else {}
            )
            edit = event.edit(
                name=spec.name,
                description=spec.description,
                location=spec.location,
                reason=REASON,
                **times,
            )
            if await self._try(f"edit event of game {spec.game_id}", edit, gone=spec.game_id):
                await event_store.save(db, update.event_id, spec)

    async def create(self, guild: discord.Guild, spec: EventSpec) -> None:
        """Create a game's event and track it. A 403 raises Blocked."""
        made = guild.create_scheduled_event(
            name=spec.name,
            start_time=spec.start,
            end_time=spec.end,
            entity_type=discord.EntityType.external,
            privacy_level=discord.PrivacyLevel.guild_only,
            location=spec.location,
            description=spec.description,
            reason=REASON,
        )
        event = await self._try(f"create event of game {spec.game_id}", made)
        if isinstance(event, discord.ScheduledEvent):
            await event_store.save(self.bot.db, event.id, spec)
            log.info("game %s: event created (%s)", spec.game_id, spec.name)

    async def _try(self, what: str, call: Any, *, gone: int | None = None) -> Any:
        """Await a Discord call: its result (True for None), or False when it
        failed and was logged. NotFound counts as done (the event is gone),
        unless `gone` is given: then that game's event was deleted by hand
        meanwhile, so it is dismissed. Forbidden raises Blocked."""
        try:
            result = await call
        except discord.NotFound:
            if gone is not None:
                await event_store.dismiss(self.bot.db, gone)
                return False
            return True
        except discord.Forbidden:
            self._forbidden(what)
            raise Blocked from None
        except discord.HTTPException as exc:
            log.warning("game events: %s failed: %s", what, exc)
            return False
        self.forbidden_logged = False
        return True if result is None else result

    def _forbidden(self, what: str) -> None:
        if not self.forbidden_logged:
            log.warning(
                "game events: Discord refused to %s: the bot needs Manage Events "
                "(and Create Events); skipping until it has them",
                what,
            )
            self.forbidden_logged = True

    # ---- quick pass ------------------------------------------------------------

    async def quick(self, now: datetime | None = None) -> None:
        """Start events at puck drop, extend those of games still on and delete
        those of archived games. Uses the database and Discord's cache only."""
        now = now or datetime.now(UTC)
        guild = main_guild(self.bot)
        if guild is None:
            return
        async with self.lock:
            db = self.bot.db
            tracked = await event_store.all_tracked(db)
            cached: dict[int, discord.ScheduledEvent] = {}
            for t in tracked:
                event = guild.get_scheduled_event(t.event_id) if t.event_id else None
                if event is not None:  # not cached yet: the next sync sees to it
                    cached[event.id] = event
            if not cached:
                return
            rows = await event_store.game_rows(db, (t.game_id for t in tracked))
            done = _game_status(guild, rows, {}, _event_starts(tracked))
            try:
                for t in tracked:
                    event = cached.get(t.event_id or 0)
                    if event is None or t.game_id not in done:
                        continue
                    if await self._try(
                        f"delete event of game {t.game_id}",
                        event.delete(reason=f"{REASON} (game over)"),
                    ):
                        await event_store.forget(db, [t.game_id])
                        del cached[event.id]
                        log.info("game %s: event deleted (channels archived)", t.game_id)
                statuses = {eid: e.status.value for eid, e in cached.items()}
                for game_id, event_id in due_starts(tracked, statuses, now):
                    event = cached.get(event_id)
                    if game_id in done or event is None:
                        continue
                    await self._try(
                        f"start event of game {game_id}",
                        event.start(reason=f"{REASON} (puck drop)"),
                    )
                ends = {
                    eid: e.end_time
                    for eid, e in cached.items()
                    if e.status.value in LIVE_STATUSES and e.end_time is not None
                }
                for game_id, event_id, end in due_extensions(tracked, ends, done, now):
                    await self._try(
                        f"extend event of game {game_id}",
                        cached[event_id].edit(end_time=end, reason=f"{REASON} (game still on)"),
                    )
            except Blocked:
                return


def _event_starts(tracked: list[Tracked]) -> dict[int, datetime]:
    return {t.game_id: t.start_utc for t in tracked}


def _reopening(row: GameRow, game: ScheduledGame | None, event_start: datetime | None) -> bool:
    """An archived game postponed before it was played (no final_at) and now
    rescheduled (`store.rescheduled`): the games cog opens it again, so it
    isn't done. Without its schedule entry (the quick pass), an event made for
    another start than the row's says it was rescheduled."""
    if game is not None:
        return rescheduled(row, game)
    return (
        row.state == State.ARCHIVED
        and row.final_at is None
        and event_start is not None
        and event_start != row.start_utc
    )


def _game_status(
    guild: Any,
    rows: Mapping[int, GameRow],
    schedule: Mapping[int, ScheduledGame],
    event_starts: Mapping[int, datetime],
) -> set[int]:
    """Ids of games whose event should go. `event_starts`: game id -> the
    start its tracked event was made for."""
    done: set[int] = set()
    for game_id in {*rows, *schedule}:
        row = rows.get(game_id)
        game = schedule.get(game_id)
        if row is not None and _reopening(row, game, event_starts.get(game_id)):
            row = None  # its archived channels were the postponed date's
        text_id = row.text_channel_id if row else None
        channel = guild.get_channel(text_id) if text_id else None
        if channel is None:
            # not cached may be not cached yet (just made): gone once the game is over
            parked = row is None or row.state in (State.FINAL, State.ARCHIVED)
        else:
            category = getattr(getattr(channel, "category", None), "name", None)
            parked = names.is_parked_category(category)
        if game_done(
            row.state if row else None, game.state if game else None, text_id is not None, parked
        ):
            done.add(game_id)
    return done


async def setup(bot: Vezina) -> None:
    await bot.add_cog(GameEvents(bot))
