from datetime import UTC, datetime, timedelta, timezone

from vezina.games import event_store, store
from vezina.games.sched_events import EventSpec, Tracked, event_spec
from vezina.nhl.models import ScheduledGame

START = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


async def tracked_of(db, game_id: int) -> Tracked | None:
    return next((t for t in await event_store.all_tracked(db) if t.game_id == game_id), None)


def game(game_id=1, start=START) -> ScheduledGame:
    return ScheduledGame(game_id, "EDM", "CAR", start, "FUT", venue="Lenovo Center")


async def test_save_and_get(db):
    spec = event_spec(game())
    await event_store.save(db, 500, spec)
    assert await tracked_of(db, 1) == Tracked(1, 500, START, spec.fingerprint)
    assert await tracked_of(db, 2) is None


async def test_save_updates_the_row(db):
    await event_store.save(db, 500, event_spec(game()))
    later = START + timedelta(hours=2)
    moved = event_spec(game(start=later))
    await event_store.save(db, 501, moved)
    assert await tracked_of(db, 1) == Tracked(1, 501, later, moved.fingerprint)


async def test_save_stores_start_as_utc(db):
    eastern = timezone(timedelta(hours=-5))
    spec = event_spec(game(start=START.astimezone(eastern)))
    await event_store.save(db, 500, spec)
    row = await db.fetchone("SELECT start_utc FROM game_events WHERE game_id = 1")
    assert row is not None and row["start_utc"] == START.isoformat()
    tracked = await tracked_of(db, 1)
    assert tracked is not None and tracked.start_utc == START


async def test_dismiss_then_save_clears_it(db):
    spec = event_spec(game())
    await event_store.save(db, 500, spec)
    await event_store.dismiss(db, 1)
    assert await tracked_of(db, 1) == Tracked(1, None, START, spec.fingerprint, True)
    await event_store.dismiss(db, 99)  # unknown game: no-op
    assert await tracked_of(db, 99) is None
    await event_store.save(db, 501, spec)
    assert await tracked_of(db, 1) == Tracked(1, 501, START, spec.fingerprint, False)


async def test_all_tracked_by_start_then_id(db):
    await event_store.save(db, 503, event_spec(game(3, START + timedelta(days=1))))
    await event_store.save(db, 502, event_spec(game(2)))
    await event_store.save(db, 501, event_spec(game(1)))
    assert [t.game_id for t in await event_store.all_tracked(db)] == [1, 2, 3]


async def test_forget(db):
    for i in (1, 2, 3):
        await event_store.save(db, 500 + i, event_spec(game(i)))
    await event_store.forget(db, [1, 3, 42])
    await event_store.forget(db, [])
    assert [t.game_id for t in await event_store.all_tracked(db)] == [2]


async def test_fingerprint_round_trips(db):
    spec = EventSpec(7, "n", "d", "l", START, START + timedelta(hours=3))
    await event_store.save(db, 500, spec)
    tracked = await tracked_of(db, 7)
    assert tracked is not None and tracked.fingerprint == spec.fingerprint


async def test_game_rows_only_known_games(db):
    await store.upsert(db, game(1))
    await store.upsert(db, game(2))
    rows = await event_store.game_rows(db, [2, 3, 2])
    assert list(rows) == [2] and rows[2].home == "CAR"
    assert await event_store.game_rows(db, []) == {}


async def test_game_rows_beyond_sqlite_parameter_limit(db):
    ids = list(range(1, 1203))
    for i in ids:
        await store.upsert(db, game(i))
    rows = await event_store.game_rows(db, iter(ids))  # any iterable
    assert sorted(rows) == ids
