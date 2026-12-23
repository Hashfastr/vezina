import dataclasses
import logging
from datetime import UTC, date, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import not_found
from vezina.bot import Vezina
from vezina.cogs import game_events as cog_mod
from vezina.config import Config, GamesConfig
from vezina.games import event_store, store
from vezina.games.lifecycle import State
from vezina.games.sched_events import EXTEND_TO, GAME_LENGTH, Tracked, event_spec
from vezina.nhl.models import ScheduledGame

NOW = datetime(2026, 11, 20, 17, 0, tzinfo=UTC)  # noon in New York
TODAY = date(2026, 11, 20)
SCHEDULED = discord.EventStatus.scheduled
ACTIVE = discord.EventStatus.active
CANCELLED = discord.EventStatus.cancelled


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403), "Missing Permissions")


def http_error() -> discord.HTTPException:
    return discord.HTTPException(MagicMock(status=500), "boom")


def game(game_id=1, hours: float = 24, state="FUT", **kw) -> ScheduledGame:
    start = NOW + timedelta(hours=hours)
    return ScheduledGame(game_id, "EDM", "CAR", start, state, venue="Lenovo Center", **kw)


BROADCASTS = ({"market": "N", "countryCode": "CA", "network": "SN", "sequenceNumber": 21},)
BOT_ID = 42


class FakeGuild:
    """Scheduled events (made, listed, cached) and channels by id."""

    def __init__(self) -> None:
        self.ids = count(5000)
        self.me = SimpleNamespace(id=BOT_ID)
        self.events: dict[int, Any] = {}
        self.channels: dict[int, Any] = {}
        self.fetch_scheduled_events = AsyncMock(side_effect=lambda: list(self.events.values()))
        self.create_scheduled_event = AsyncMock(side_effect=self._create)

    def event(
        self,
        event_id: int | None = None,
        status=SCHEDULED,
        *,
        end: datetime | None = None,
        creator_id: int | None = None,
        **says: Any,
    ) -> Any:
        """An event; `says`: its name, start_time, description, location."""
        ev = MagicMock(spec=discord.ScheduledEvent)
        ev.id = next(self.ids) if event_id is None else event_id
        ev.status = status
        ev.end_time = end
        ev.creator_id = creator_id
        ev.name = says.get("name", "")
        ev.start_time = says.get("start_time", NOW)
        ev.description = says.get("description")
        ev.location = says.get("location")
        ev.delete = AsyncMock(side_effect=lambda **kw: self.events.pop(ev.id, None))
        ev.edit = AsyncMock()
        ev.start = AsyncMock()
        self.events[ev.id] = ev
        return ev

    async def _create(self, *, end_time: datetime, **kwargs) -> Any:
        says = {k: kwargs[k] for k in ("name", "start_time", "description", "location")}
        return self.event(end=end_time, creator_id=BOT_ID, **says)

    def get_scheduled_event(self, event_id: int) -> Any:
        return self.events.get(event_id)

    def channel(self, channel_id: int, category: str = "Games") -> Any:
        ch = SimpleNamespace(id=channel_id, category=SimpleNamespace(name=category))
        self.channels[channel_id] = ch
        return ch

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)


@pytest.fixture
def env(db):
    guild = FakeGuild()
    games: list[ScheduledGame] = []
    nhl = SimpleNamespace(schedule=AsyncMock(side_effect=lambda day: games if day == TODAY else []))
    modlog = SimpleNamespace(queue=MagicMock())
    bot = SimpleNamespace(
        config=Config(), db=db, nhl=nhl, guilds=[guild], get_cog={"ModLog": modlog}.get
    )
    cog = cog_mod.GameEvents(cast(Vezina, bot))
    return cog, SimpleNamespace(guild=guild, games=games, nhl=nhl, modlog=modlog, bot=bot)


async def track(db, g: ScheduledGame, event) -> None:
    """A game_events row for `g`'s `event`, as made for `g`."""
    await event_store.save(db, event.id, event_spec(g))


async def open_game(db, g: ScheduledGame, state: State, channel_id: int | None) -> None:
    await store.upsert(db, g)
    await store.update(db, g.id, state=state, text_channel_id=channel_id)


async def tracked(db) -> dict[int, Tracked]:
    return {t.game_id: t for t in await event_store.all_tracked(db)}


# ---- sync ----------------------------------------------------------------------


async def test_sync_creates_events_then_is_idempotent(env, db):
    cog, m = env
    first, second = game(2, 30), game(1, 5)
    m.games.extend([first, second, game(3, 24 * 20)])  # the last is past the window

    todo = await cog.sync(NOW)
    assert todo is not None and [c.spec.game_id for c in todo.creates] == [1, 2]
    days = [c.args[0] for c in m.nhl.schedule.await_args_list]
    assert days == [TODAY, TODAY + timedelta(days=7), TODAY + timedelta(days=14)]

    call = m.guild.create_scheduled_event.await_args_list[0].kwargs
    spec = event_spec(second)
    assert call == {
        "name": "Oilers at Hurricanes",
        "start_time": second.start_utc,
        "end_time": second.start_utc + GAME_LENGTH,
        "entity_type": discord.EntityType.external,
        "privacy_level": discord.PrivacyLevel.guild_only,
        "location": "Lenovo Center, Raleigh, NC",
        "description": spec.description,
        "reason": cog_mod.REASON,
    }
    rows = await tracked(db)
    assert sorted(rows) == [1, 2]
    assert rows[1] == Tracked(1, 5000, second.start_utc, spec.fingerprint)
    assert rows[2].event_id == 5001

    again = await cog.sync(NOW + timedelta(minutes=15))
    assert again is not None and again.empty
    assert m.guild.create_scheduled_event.await_count == 2
    for ev in m.guild.events.values():
        ev.edit.assert_not_awaited()
        ev.delete.assert_not_awaited()


async def test_sync_takes_the_lock_per_create_not_across_them(env, db):
    """Up to MAX_CREATES rate-limited creates mustn't hold up the quick pass
    (nor the NHL schedule fetch): the lock is taken once for the plan, then
    once per create."""
    cog, m = env
    m.games.extend([game(1, 5), game(2, 30), game(3, 50)])
    held_during_fetch: list[bool] = []
    schedule = m.nhl.schedule.side_effect
    m.nhl.schedule.side_effect = lambda day: (
        held_during_fetch.append(cog.lock.locked()) or (schedule(day))
    )
    takes = 0
    acquire = cog.lock.acquire

    async def counted() -> bool:
        nonlocal takes
        takes += 1
        return await acquire()

    cog.lock.acquire = counted  # type: ignore[method-assign]

    todo = await cog.sync(NOW)

    assert todo is not None and len(todo.creates) == 3
    assert takes == 1 + 3
    assert not any(held_during_fetch)
    assert not cog.lock.locked()


async def test_sync_applies_plan(env, db):
    cog, m = env
    by_hand = game(1, 10)
    archived = game(2, -4, state="OFF")
    changed = game(3, -0.5, state="LIVE", broadcasts=BROADCASTS)
    cancelled = game(4, 20)
    new = game(5, 30)
    m.games.extend([by_hand, archived, changed, cancelled, new])
    g = m.guild
    await track(db, by_hand, SimpleNamespace(id=4001))  # deleted by hand: not in the guild
    await track(db, archived, archived_ev := g.event(4002, ACTIVE))
    await open_game(db, archived, State.ARCHIVED, 77)
    await track(db, game(3, -0.5, state="LIVE"), changed_ev := g.event(4003, ACTIVE))
    await open_game(db, changed, State.LIVE, 88)
    g.channel(88)
    await track(db, cancelled, cancelled_ev := g.event(4004, CANCELLED))

    todo = await cog.sync(NOW)
    assert todo is not None

    rows = await tracked(db)
    assert rows[1] == dataclasses.replace(rows[1], event_id=None, dismissed=True)
    assert [c.args[0] for c in m.modlog.queue.call_args_list] == [
        f"📅 Game event for NHL game {i} was removed by hand; the bot won't put it back"
        for i in (1, 4)
    ]

    archived_ev.delete.assert_awaited_once_with(reason=f"{cog_mod.REASON} (game over)")
    assert 2 not in rows

    changed_ev.edit.assert_awaited_once()
    edit = changed_ev.edit.await_args.kwargs
    assert "start_time" not in edit and "end_time" not in edit  # started: not moved
    assert edit["description"] == "🇨🇦 SN"
    assert edit["name"] == "Oilers at Hurricanes" and edit["reason"] == cog_mod.REASON
    assert rows[3].fingerprint == event_spec(changed).fingerprint

    cancelled_ev.delete.assert_awaited_once_with(reason=f"{cog_mod.REASON} (cancelled)")
    assert rows[4].dismissed and rows[4].event_id is None  # kept: never recreated

    assert [c.kwargs["start_time"] for c in g.create_scheduled_event.await_args_list] == [
        new.start_utc
    ]
    assert rows[5].event_id == 5000


async def test_sync_moves_rescheduled_game(env, db):
    cog, m = env
    old = game(1, 10)
    await track(db, old, ev := m.guild.event(4001))
    moved = game(1, 34)
    m.games.append(moved)
    await cog.sync(NOW)
    edit = ev.edit.await_args.kwargs
    assert (edit["start_time"], edit["end_time"]) == (
        moved.start_utc,
        moved.start_utc + GAME_LENGTH,
    )
    assert (await tracked(db))[1].start_utc == moved.start_utc


async def test_sync_deletes_event_when_channel_parked(env, db):
    cog, m = env
    g = game(1, -3, state="LIVE")
    m.games.append(g)
    await track(db, g, ev := m.guild.event(4001, ACTIVE))
    await open_game(db, g, State.FINAL, 90)
    m.guild.channel(90, "Archive")
    await cog.sync(NOW)
    ev.delete.assert_awaited_once()
    assert await tracked(db) == {}


async def test_sync_keeps_finished_game_event_while_channels_open(env, db):
    cog, m = env
    g = game(1, -3, state="OFF")
    m.games.append(g)
    await track(db, g, ev := m.guild.event(4001, ACTIVE))
    await open_game(db, g, State.FINAL, 90)
    m.guild.channel(90)
    todo = await cog.sync(NOW)
    assert todo is not None and todo.empty
    ev.delete.assert_not_awaited()


async def test_sync_forbidden_stops_the_run_and_logs_once(env, db, caplog):
    cog, m = env
    m.games.extend([game(1, 5), game(2, 6)])
    m.guild.create_scheduled_event.side_effect = forbidden()
    caplog.set_level(logging.WARNING, logger=cog_mod.log.name)

    todo = await cog.sync(NOW)
    assert todo is not None and len(todo.creates) == 2
    assert m.guild.create_scheduled_event.await_count == 1  # stopped at the first 403
    assert cog.forbidden_logged and await tracked(db) == {}

    await cog.sync(NOW)
    refused = [r for r in caplog.records if "needs Manage Events" in r.getMessage()]
    assert len(refused) == 1

    m.guild.create_scheduled_event.side_effect = m.guild._create
    await cog.sync(NOW)
    assert not cog.forbidden_logged and sorted(await tracked(db)) == [1, 2]


async def test_sync_forbidden_on_delete_skips_creates(env, db):
    cog, m = env
    old = game(1, 10)
    await track(db, old, ev := m.guild.event(4001))
    ev.delete.side_effect = forbidden()
    m.games.append(game(2, 5))  # `old` is no longer scheduled
    cog.missing = {1}  # nor was it last sync
    await cog.sync(NOW)
    m.guild.create_scheduled_event.assert_not_awaited()
    assert sorted(await tracked(db)) == [1]


async def test_sync_listing_forbidden(env, db):
    cog, m = env
    m.games.append(game())
    m.guild.fetch_scheduled_events.side_effect = forbidden()
    assert await cog.sync(NOW) is None
    assert cog.forbidden_logged
    m.guild.create_scheduled_event.assert_not_awaited()


async def test_sync_schedule_unavailable_changes_nothing(env, db):
    cog, m = env
    old = game(1, 10)
    await track(db, old, ev := m.guild.event(4001))
    m.nhl.schedule.side_effect = RuntimeError("NHL down")
    assert await cog.sync(NOW) is None
    m.guild.fetch_scheduled_events.assert_not_awaited()
    ev.delete.assert_not_awaited()
    assert sorted(await tracked(db)) == [1]


async def test_sync_without_guild(env):
    cog, m = env
    m.bot.guilds.clear()
    assert await cog.sync(NOW) is None
    m.nhl.schedule.assert_not_awaited()


async def test_sync_errors_are_per_event(env, db):
    cog, m = env
    g = m.guild
    failing, vanished, edited = game(1, 10), game(2, 11), game(3, 12)
    m.games.append(dataclasses.replace(edited, venue="Elsewhere"))
    m.games.extend([game(4, 13), game(5, 14)])
    await track(db, failing, failing_ev := g.event(4001))
    failing_ev.delete.side_effect = http_error()
    await track(db, vanished, vanished_ev := g.event(4002))
    vanished_ev.delete.side_effect = not_found()
    await track(db, edited, edited_ev := g.event(4003))
    edited_ev.edit.side_effect = not_found()  # deleted by hand meanwhile
    made = iter([http_error(), None])

    async def create(**kwargs):
        if error := next(made):
            raise error
        return g.event()

    g.create_scheduled_event.side_effect = create

    cog.missing = {1, 2}  # unlisted last sync too: deleted
    await cog.sync(NOW)
    rows = await tracked(db)
    assert rows[1].event_id == 4001  # kept: retried next sync
    assert 2 not in rows  # already gone: done
    assert rows[3].event_id is None and rows[3].dismissed
    assert 4 not in rows and rows[5].event_id == 5000
    assert g.create_scheduled_event.await_count == 2


async def test_sync_unlisted_game_deleted_only_when_missing_twice(env, db):
    cog, m = env
    listed = game(2, 5)
    m.games.append(listed)
    await track(db, game(1, 10), ev := m.guild.event(4001))

    await cog.sync(NOW)  # an empty or partial schedule reply: kept
    ev.delete.assert_not_awaited()
    assert cog.missing == {1}

    m.games.append(game(1, 10))  # listed again: forgiven
    await cog.sync(NOW)
    ev.delete.assert_not_awaited()
    assert cog.missing == set()

    m.games.remove(game(1, 10))
    await cog.sync(NOW)
    ev.delete.assert_not_awaited()
    await cog.sync(NOW)
    ev.delete.assert_awaited_once_with(reason=f"{cog_mod.REASON} (no longer scheduled)")
    assert sorted(await tracked(db)) == [2]


async def test_sync_unavailable_schedule_keeps_missing(env, db):
    cog, m = env
    await track(db, game(1, 10), ev := m.guild.event(4001))
    cog.missing = {1}
    m.nhl.schedule.side_effect = RuntimeError("NHL down")
    await cog.sync(NOW)
    assert cog.missing == {1}
    ev.delete.assert_not_awaited()


async def test_sync_adopts_event_whose_row_failed_to_save(env, db, monkeypatch):
    cog, m = env
    g = game(1, 10)
    m.games.append(g)
    save = event_store.save
    monkeypatch.setattr(event_store, "save", AsyncMock(side_effect=RuntimeError("disk")))
    with pytest.raises(RuntimeError):
        await cog.sync(NOW)
    assert m.guild.create_scheduled_event.await_count == 1
    assert await tracked(db) == {}
    (made,) = m.guild.events.values()

    monkeypatch.setattr(event_store, "save", save)
    todo = await cog.sync(NOW)
    assert todo is not None and todo.empty  # adopted, already up to date
    assert m.guild.create_scheduled_event.await_count == 1
    rows = await tracked(db)
    assert rows[1] == Tracked(1, made.id, g.start_utc, event_spec(g).fingerprint)
    made.edit.assert_not_awaited()


async def test_sync_adopted_event_edited_to_match(env, db):
    cog, m = env
    g = game(1, 10)
    m.games.append(g)
    old = m.guild.event(
        4001,
        end=g.start_utc + GAME_LENGTH,
        creator_id=BOT_ID,
        name="Oilers at Hurricanes",
        start_time=g.start_utc,
        description="stale",
        location="Lenovo Center, Raleigh, NC",
    )
    await cog.sync(NOW)
    m.guild.create_scheduled_event.assert_not_awaited()
    assert old.edit.await_args.kwargs["description"] == event_spec(g).description
    assert (await tracked(db))[1].event_id == 4001


async def test_sync_does_not_adopt_others_or_unmatched_events(env, db):
    cog, m = env
    g = game(1, 10)
    m.games.append(g)
    says = {"name": "Oilers at Hurricanes", "start_time": g.start_utc}
    m.guild.event(4001, creator_id=7, **says)  # a moderator's
    m.guild.event(4002, CANCELLED, creator_id=BOT_ID, **says)
    m.guild.event(4003, creator_id=BOT_ID, name="Oilers at Hurricanes")  # other time
    await cog.sync(NOW)
    assert m.guild.create_scheduled_event.await_count == 1
    assert (await tracked(db))[1].event_id == 5000


async def test_sync_rescheduled_archived_game_gets_event(env, db):
    cog, m = env
    postponed = game(1, -24)
    await open_game(db, postponed, State.ARCHIVED, 77)  # postponed with channels open
    rescheduled = game(1, 48)
    m.games.append(rescheduled)
    await cog.sync(NOW)
    assert (await tracked(db))[1].start_utc == rescheduled.start_utc
    ev = m.guild.events[5000]

    await cog.quick(NOW)  # the games cog hasn't reset the row yet: kept
    ev.delete.assert_not_awaited()
    assert sorted(await tracked(db)) == [1]


async def test_sync_archived_game_that_was_played_stays_done(env, db):
    cog, m = env
    g = game(1, 48)
    m.games.append(g)
    await open_game(db, game(1, -24), State.ARCHIVED, 77)
    await store.update(db, 1, final_at=NOW - timedelta(hours=20))
    await cog.sync(NOW)
    m.guild.create_scheduled_event.assert_not_awaited()


# ---- quick ----------------------------------------------------------------------


async def test_quick_deletes_archived_and_starts_due(env, db):
    cog, m = env
    g = m.guild
    archived, due, later, uncached = game(1, -1), game(2, -0.1), game(3, 1), game(4, -0.1)
    await track(db, archived, archived_ev := g.event(4001))
    await open_game(db, archived, State.ARCHIVED, 77)
    await track(db, due, due_ev := g.event(4002))
    await open_game(db, due, State.LIVE, 88)
    g.channel(88)
    await track(db, later, later_ev := g.event(4003))
    await track(db, uncached, SimpleNamespace(id=4004))
    await event_store.save(db, 4005, event_spec(game(5, -0.1)))
    await event_store.dismiss(db, 5)

    await cog.quick(NOW)
    archived_ev.delete.assert_awaited_once_with(reason=f"{cog_mod.REASON} (game over)")
    archived_ev.start.assert_not_awaited()
    due_ev.start.assert_awaited_once_with(reason=f"{cog_mod.REASON} (puck drop)")
    later_ev.start.assert_not_awaited()
    assert sorted(await tracked(db)) == [2, 3, 4, 5]
    m.nhl.schedule.assert_not_awaited()


async def test_quick_does_not_start_done_game_whose_delete_failed(env, db):
    cog, m = env
    g = game(1, -0.1)
    await track(db, g, ev := m.guild.event(4001))
    await open_game(db, g, State.ARCHIVED, 77)
    ev.delete.side_effect = http_error()
    await cog.quick(NOW)
    ev.start.assert_not_awaited()
    assert sorted(await tracked(db)) == [1]


async def test_quick_forbidden_stops_quietly(env, db):
    cog, m = env
    archived, due = game(1, -1), game(2, -0.1)
    await track(db, archived, archived_ev := m.guild.event(4001))
    await open_game(db, archived, State.ARCHIVED, 77)
    await track(db, due, due_ev := m.guild.event(4002))
    archived_ev.delete.side_effect = forbidden()
    await cog.quick(NOW)
    due_ev.start.assert_not_awaited()
    assert cog.forbidden_logged
    assert sorted(await tracked(db)) == [1, 2]


async def test_quick_keeps_event_while_new_channel_not_cached(env, db):
    cog, m = env
    live, final = game(1, -0.5, state="LIVE"), game(2, -3, state="OFF")
    await track(db, live, live_ev := m.guild.event(4001, ACTIVE))
    await open_game(db, live, State.OPEN, 88)  # just made: not in the cache yet
    await track(db, final, final_ev := m.guild.event(4002, ACTIVE))
    await open_game(db, final, State.FINAL, 89)  # over, and its channel is gone
    await cog.quick(NOW)
    live_ev.delete.assert_not_awaited()
    final_ev.delete.assert_awaited_once()
    assert sorted(await tracked(db)) == [1]


async def test_sync_keeps_event_while_new_channel_not_cached(env, db):
    cog, m = env
    g = game(1, 0.5)
    m.games.append(g)
    await track(db, g, ev := m.guild.event(4001))
    await open_game(db, g, State.OPEN, 88)  # just made: not in the cache yet
    await cog.sync(NOW)
    ev.delete.assert_not_awaited()
    assert sorted(await tracked(db)) == [1]


async def test_quick_extends_event_of_game_still_on(env, db):
    cog, m = env
    g = m.guild
    long_game, archived = game(1, -3.2, state="LIVE"), game(2, -3.2, state="OFF")
    soon = NOW + timedelta(minutes=10)
    await track(db, long_game, long_ev := g.event(4001, ACTIVE, end=soon))
    await open_game(db, long_game, State.LIVE, 88)
    g.channel(88)
    await track(db, archived, archived_ev := g.event(4002, ACTIVE, end=soon))
    await open_game(db, archived, State.ARCHIVED, 89)

    await cog.quick(NOW)
    long_ev.edit.assert_awaited_once_with(
        end_time=NOW + EXTEND_TO, reason=f"{cog_mod.REASON} (game still on)"
    )
    archived_ev.edit.assert_not_awaited()
    archived_ev.delete.assert_awaited_once()

    m.games.append(long_game)
    long_ev.end_time = NOW + EXTEND_TO
    todo = await cog.sync(NOW + timedelta(minutes=1))
    assert todo is not None and todo.empty  # the sync leaves the end alone
    long_ev.edit.assert_awaited_once()


async def test_quick_nothing_cached(env, db):
    cog, _ = env
    await track(db, game(1, -0.1), SimpleNamespace(id=4001))
    await cog.quick(NOW)
    assert sorted(await tracked(db)) == [1]


async def test_quick_without_guild(env):
    cog, m = env
    m.bot.guilds.clear()
    await cog.quick(NOW)


# ---- loading ------------------------------------------------------------------


async def test_cog_load_disabled_starts_no_loops(env, monkeypatch):
    cog, m = env
    m.bot.config = Config(games=GamesConfig(events_enabled=False))
    starts = [MagicMock(), MagicMock()]
    monkeypatch.setattr(cog.sync_loop, "start", starts[0])
    monkeypatch.setattr(cog.quick_loop, "start", starts[1])
    await cog.cog_load()
    for start in starts:
        start.assert_not_called()


async def test_cog_load_starts_loops_at_configured_interval(env, monkeypatch):
    cog, m = env
    m.bot.config = Config(games=GamesConfig(events_sync_minutes=7.0))
    starts = [MagicMock(), MagicMock()]
    monkeypatch.setattr(cog.sync_loop, "start", starts[0])
    monkeypatch.setattr(cog.quick_loop, "start", starts[1])
    await cog.cog_load()
    assert cog.sync_loop.minutes == 7.0
    for start in starts:
        start.assert_called_once()
