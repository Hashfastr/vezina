from datetime import UTC, datetime, timedelta

from vezina.moderation import quarantine

NOW = datetime(2026, 11, 1, tzinfo=UTC)


async def test_add_lift_restore(db):
    assert await quarantine.add(db, 42, 7)
    assert not await quarantine.add(db, 42, 8)  # the first report is kept
    assert await quarantine.is_quarantined(db, 42)
    assert await quarantine.quarantined_ids(db) == {42}
    row = await quarantine.lift(db, 42)
    assert row is not None and row[:2] == (42, 7)
    assert not await quarantine.is_quarantined(db, 42)
    assert await quarantine.lift(db, 42) is None
    await quarantine.restore(db, row)
    assert await quarantine.lift(db, 42) == row
    assert not await quarantine.remove(db, 42)


def test_needs_renewal():
    assert quarantine.needs_renewal(None, NOW)
    assert quarantine.needs_renewal(NOW + timedelta(days=1), NOW)
    assert not quarantine.needs_renewal(NOW + timedelta(days=27), NOW)
