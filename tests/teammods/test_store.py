from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from vezina.teammods import store

NOW = datetime(2026, 1, 1, tzinfo=UTC)


async def test_team_mod_rows(db):
    assert not await store.is_team_mod(db, 5, "TOR")
    await store.add_team_mod(db, 5, "TOR")
    await store.add_team_mod(db, 5, "TOR")  # idempotent
    await store.add_team_mod(db, 3, "TOR")
    await store.add_team_mod(db, 9, "EDM")
    assert await store.is_team_mod(db, 5, "TOR")
    assert not await store.is_team_mod(db, 5, "EDM")
    assert await store.team_mods_for(db, "TOR") == [3, 5]
    assert await store.all_team_mods(db) == [("EDM", 9), ("TOR", 3), ("TOR", 5)]
    assert await store.remove_team_mod(db, 5, "TOR")
    assert not await store.remove_team_mod(db, 5, "TOR")
    assert await store.team_mods_for(db, "TOR") == [3]


async def test_nomination_lifecycle(db):
    nid = await store.create_nomination(db, "TOR", 2, 1, poll_hours=48, now=NOW)
    assert await store.has_open_nomination(db, 2)
    await store.set_poll_message(db, nid, 10, 20)
    nom = await store.get_nomination(db, nid)
    assert (nom.team, nom.nominee_id, nom.channel_id, nom.message_id) == ("TOR", 2, 10, 20)
    assert nom.closes_at == (NOW + timedelta(hours=48)).isoformat()
    assert await store.due_nominations(db, NOW + timedelta(hours=47)) == []
    assert [n.id for n in await store.due_nominations(db, NOW + timedelta(hours=48))] == [nid]
    await store.set_status(db, nid, "passed")
    assert not await store.has_open_nomination(db, 2)
    assert await store.due_nominations(db, NOW + timedelta(days=9)) == []
    assert await store.get_nomination(db, 999) is None


async def test_set_status_rejects_unknown(db):
    with pytest.raises(ValueError):
        await store.set_status(db, 1, "open")


def chan(category):
    return SimpleNamespace(category=SimpleNamespace(name=category) if category else None)


async def test_team_for_channel():
    assert (await store.team_for_channel(chan("Toronto Maple Leafs"))).abbrev == "TOR"
    assert await store.team_for_channel(chan("Hockey")) is None
    assert await store.team_for_channel(chan(None)) is None
