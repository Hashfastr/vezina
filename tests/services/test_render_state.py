from datetime import UTC, datetime, timedelta

from vezina.services import render_state

T0 = datetime(2026, 11, 25, tzinfo=UTC)
HOUR = timedelta(hours=1)


def test_fingerprint_is_stable_and_order_independent_for_keys():
    a = render_state.fingerprint({"b": 1, "a": [T0, 2]})
    assert a == render_state.fingerprint({"a": [T0, 2], "b": 1})
    assert a != render_state.fingerprint({"a": [T0, 3], "b": 1})


async def test_current_until_data_changes_or_it_ages(db):
    assert not await render_state.is_current(db, "k", "fp1", T0, HOUR)
    await render_state.mark_drawn(db, "k", "fp1", T0)
    assert await render_state.is_current(db, "k", "fp1", T0 + HOUR / 2, HOUR)
    assert not await render_state.is_current(db, "k", "fp2", T0, HOUR)
    assert not await render_state.is_current(db, "k", "fp1", T0 + HOUR, HOUR)
    await render_state.forget(db, "k")
    assert not await render_state.is_current(db, "k", "fp1", T0, HOUR)


async def test_corrupt_state_means_redraw(db):
    await db.kv_set("k", "not json")
    assert not await render_state.is_current(db, "k", "fp", T0, HOUR)
    await db.kv_set("k", '{"fp": "fp"}')
    assert not await render_state.is_current(db, "k", "fp", T0, HOUR)
