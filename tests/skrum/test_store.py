from datetime import UTC, datetime

from vezina.skrum import store

T = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)


async def test_mutes_roundtrip(db):
    await store.set_mute(db, 10, 1, T)
    await store.set_mute(db, 10, 1, T.replace(hour=21))  # extends
    await store.set_mute(db, 11, 2, T)
    assert sorted(await store.all_mutes(db)) == [
        (10, 1, T.replace(hour=21).isoformat()),
        (11, 2, T.isoformat()),
    ]
    await store.remove_mute(db, 10, 1)
    assert await store.all_mutes(db) == [(11, 2, T.isoformat())]


async def test_remute_never_shortens(db):
    await store.set_mute(db, 10, 1, T.replace(hour=21))
    await store.set_mute(db, 10, 1, T)  # shorter: ignored
    assert await store.all_mutes(db) == [(10, 1, T.replace(hour=21).isoformat())]
