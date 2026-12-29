import sqlite3
from datetime import UTC, datetime

import pytest

from vezina.games import store
from vezina.games.lifecycle import State
from vezina.games.store import GameRow
from vezina.nhl.models import ScheduledGame

START = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


async def get_row(db, game_id: int) -> GameRow:
    row = await store.get(db, game_id)
    assert row is not None
    return row


def game(game_id=1, start=START, away="EDM", home="CAR"):
    return ScheduledGame(game_id, away, home, start, "FUT")


async def test_upsert_and_get(db):
    await store.upsert(db, game())
    row = await get_row(db, 1)
    assert (row.away, row.home, row.start_utc, row.state) == ("EDM", "CAR", START, "scheduled")
    assert row.last_sort_order == -1 and row.final_at is None
    assert await store.get(db, 2) is None


async def test_upsert_refreshes_start_but_keeps_state(db):
    await store.upsert(db, game())
    await store.update(db, 1, state=State.OPEN, text_channel_id=10)
    later = datetime(2026, 11, 23, tzinfo=UTC)
    await store.upsert(db, game(start=later))
    row = await get_row(db, 1)
    assert row.start_utc == later and row.state == "open" and row.text_channel_id == 10


async def test_upsert_keeps_the_game_type(db):
    """The stocks game reads it (preseason / playoff games never close trading);
    a response without one (None) doesn't clear a known type."""
    from dataclasses import replace

    await store.upsert(db, game())
    assert (await get_row(db, 1)).game_type is None  # unknown
    await store.upsert(db, replace(game(), game_type=3))
    assert (await get_row(db, 1)).game_type == 3
    await store.upsert(db, game())
    assert (await get_row(db, 1)).game_type == 3


async def test_update_fields(db):
    await store.upsert(db, game())
    final = datetime(2026, 11, 22, 2, 30, tzinfo=UTC)
    await store.update(
        db, 1, state=State.FINAL, final_at=final, voice_channel_id=11, webhook_url="https://w"
    )
    row = await get_row(db, 1)
    assert (row.state, row.final_at, row.voice_channel_id, row.webhook_url) == (
        "final",
        final,
        11,
        "https://w",
    )
    await store.update(db, 1)  # no-op


async def test_update_rejects_unknown_columns(db):
    with pytest.raises(ValueError):
        await store.update(db, 1, last_sort_order=5)


async def test_list_active_excludes_archived_and_sorts(db):
    await store.upsert(db, game(1, datetime(2026, 11, 23, tzinfo=UTC)))
    await store.upsert(db, game(2, START))
    await store.upsert(db, game(3, START))
    await store.update(db, 3, state=State.ARCHIVED)
    assert [r.game_id for r in await store.list_active(db)] == [2, 1]


async def _live_post(db, game_id=1):
    await db.execute(
        "INSERT INTO live_posts (game_id, fingerprint, message_id, signature) "
        "VALUES (?, 'f', 1, 's')",
        (game_id,),
    )


async def _fail_live_posts_delete(db):
    await db.execute(
        "CREATE TRIGGER boom BEFORE DELETE ON live_posts BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )


async def test_mark_archived_drops_live_posts(db):
    await store.upsert(db, game())
    await store.update(db, 1, state=State.FINAL, webhook_url="https://hook")
    await _live_post(db)
    await store.mark_archived(db, 1)
    row = await get_row(db, 1)
    assert row.state == State.ARCHIVED.value and row.webhook_url is None
    assert await db.fetchall("SELECT * FROM live_posts") == []


async def test_mark_archived_is_atomic(db):
    await store.upsert(db, game())
    await store.update(db, 1, state=State.FINAL, webhook_url="https://hook")
    await _live_post(db)
    await _fail_live_posts_delete(db)
    with pytest.raises(sqlite3.IntegrityError):
        await store.mark_archived(db, 1)
    row = await get_row(db, 1)
    assert row.state == State.FINAL.value and row.webhook_url == "https://hook"


async def test_reset_for_reopen_is_atomic(db):
    await store.upsert(db, game())
    await store.update(db, 1, state=State.ARCHIVED, text_channel_id=5)
    await _live_post(db)
    await _fail_live_posts_delete(db)
    with pytest.raises(sqlite3.IntegrityError):
        await store.reset_for_reopen(db, 1)
    row = await get_row(db, 1)
    assert row.state == State.ARCHIVED.value and row.text_channel_id == 5


async def test_mark_archived_ends_that_games_updates(db):
    from vezina.games import updates

    await store.upsert(db, game(1))
    await updates.subscribe(db, 1, 10)
    await updates.subscribe(db, 2, 10)
    await store.mark_archived(db, 1)
    assert await updates.subscribers(db, 1) == []
    assert await updates.subscribers(db, 2) == [10]  # other games untouched


async def test_mark_archived_drops_last_topic(db):
    await store.upsert(db, game(1))
    await store.upsert(db, game(2))
    await db.kv_set(store.topic_key(1), '{"text": "P2", "at": null}')
    await db.kv_set(store.topic_key(2), '{"text": "P1", "at": null}')
    await store.mark_archived(db, 1)
    assert await db.kv_get("topic:1") is None
    assert await db.kv_get("topic:2") is not None  # other games untouched


async def test_last_topic_round_trip_and_corrupt_values(db):
    assert await store.load_topic(db, 1) == (None, None)
    await store.save_topic(db, 1, "EDM at CAR", START)
    assert await store.load_topic(db, 1) == ("EDM at CAR", START)
    for corrupt in ("{", '{"text": "P2", "at": null}', '{"at": "2026-11-22"}', "[]"):
        await db.kv_set(store.topic_key(1), corrupt)
        assert await store.load_topic(db, 1) == (None, None)


async def test_reset_for_reopen_drops_last_topic(db):
    await store.upsert(db, game())
    await store.update(db, 1, state=State.ARCHIVED, text_channel_id=5)
    await db.kv_set(store.topic_key(1), '{"text": "Final", "at": null}')
    await store.reset_for_reopen(db, 1)
    assert await db.kv_get("topic:1") is None


async def test_latest_in_states(db):
    assert await store.latest_in_states(db, store.FINISHED) is None
    await store.upsert(db, game(1, START.replace(day=20)))
    await store.upsert(db, game(2, START.replace(day=21)))
    await store.upsert(db, game(3, START.replace(day=23)))  # later, but not finished
    await store.update(db, 1, state=State.FINAL)
    await store.update(db, 2, state=State.ARCHIVED)
    latest = await store.latest_in_states(db, store.FINISHED)
    assert latest is not None and latest.game_id == 2
    only_final = await store.latest_in_states(db, [State.FINAL.value])
    assert only_final is not None and only_final.game_id == 1


async def test_postponed_game_archived_unplayed_is_revived_when_rescheduled(db):
    await store.upsert(db, game())
    await store.update(db, 1, state=State.OPEN, text_channel_id=10, voice_channel_id=11)
    await store.mark_archived(db, 1)  # postponed after its channels opened
    await store.upsert(db, game())  # same date: still the postponed game
    assert (await get_row(db, 1)).state == "archived"
    later = datetime(2027, 1, 5, tzinfo=UTC)
    await store.upsert(db, game(start=later))
    row = await get_row(db, 1)
    assert (row.state, row.start_utc, row.text_channel_id, row.voice_channel_id) == (
        "scheduled",
        later,
        None,
        None,
    )


async def test_played_or_missed_games_stay_archived(db):
    await store.upsert(db, game(1))
    await store.update(db, 1, state=State.ARCHIVED, final_at=START)  # played
    await store.upsert(db, game(1, start=START.replace(day=25)))
    assert (await get_row(db, 1)).state == "archived"
    await store.upsert(db, game(2))
    await store.update(db, 2, state=State.ARCHIVED)  # first seen final: missed
    await store.upsert(db, ScheduledGame(2, "EDM", "CAR", START.replace(day=25), "OFF"))
    assert (await get_row(db, 2)).state == "archived"


async def test_times_are_stored_in_utc_so_text_comparison_holds(db):
    from datetime import timedelta, timezone

    eastern = timezone(timedelta(hours=-5))
    await store.upsert(db, game(1, start=datetime(2026, 11, 21, 23, 0, tzinfo=eastern)))
    await store.upsert(db, game(2, start=datetime(2026, 11, 22, 3, 0, tzinfo=UTC)))
    raw = await db.fetchone("SELECT start_utc FROM games WHERE game_id = 1")
    assert raw["start_utc"] == "2026-11-22T04:00:00+00:00"
    # 03:30 UTC written as 22:30 Eastern: only game 2 started before it
    until = datetime(2026, 11, 21, 22, 30, tzinfo=eastern)
    found = await store.in_states(db, ["scheduled"], START, until)
    assert [r.game_id for r in found] == [2]


async def test_game_for_channel(db):
    await store.upsert(db, game(1))
    await store.update(db, 1, text_channel_id=555)
    assert await store.game_for_channel(db, 555) == 1
    assert await store.game_for_channel(db, 556) is None


async def test_summary_pending(db):
    final_at = datetime(2026, 11, 22, 3, 0, tzinfo=UTC)
    for game_id, webhook in ((7, "https://hook/7"), (8, None)):
        await store.upsert(db, game(game_id))
        await store.update(db, game_id, state=State.FINAL, webhook_url=webhook, final_at=final_at)
    await store.upsert(db, game(9))  # not final yet
    await store.update(db, 9, webhook_url="https://hook/9")
    assert await store.summary_pending(db) == [7]
    await store.mark_summary_posted(db, 7)
    assert await store.summary_pending(db) == []


async def test_cursor_never_moves_backwards_unless_rewound(db):
    await store.upsert(db, game(1))
    await store.save_sort_order(db, 1, 500)
    await store.save_sort_order(db, 1, 299)  # a recovered late period end
    assert (await get_row(db, 1)).last_sort_order == 500
    await store.rewind_sort_order(db, 1, 299)  # the feed was renumbered
    assert (await get_row(db, 1)).last_sort_order == 299
