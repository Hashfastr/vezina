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
    nid = await store.create_nomination(db, "TOR", 2, 1, NOW + timedelta(hours=48), now=NOW)
    assert await store.has_open_nomination(db, 2)
    await store.set_poll_message(db, nid, 10, 20)
    nom = await store.get_nomination(db, nid)
    assert nom is not None
    assert (nom.team, nom.nominee_id, nom.channel_id, nom.message_id) == ("TOR", 2, 10, 20)
    assert nom.closes_at == (NOW + timedelta(hours=48)).isoformat()
    assert await store.due_nominations(db, NOW + timedelta(hours=47)) == []
    assert [n.id for n in await store.due_nominations(db, NOW + timedelta(hours=48))] == [nid]
    assert await store.set_status(db, nid, "passed")
    assert not await store.set_status(db, nid, "vetoed")  # claim-once: already closed
    nom = await store.get_nomination(db, nid)
    assert nom is not None and nom.status == "passed"
    assert not await store.has_open_nomination(db, 2)
    assert await store.due_nominations(db, NOW + timedelta(days=9)) == []
    assert await store.get_nomination(db, 999) is None


async def test_set_status_rejects_unknown(db):
    with pytest.raises(ValueError):
        await store.set_status(db, 1, "open")


def chan(category):
    return SimpleNamespace(category=SimpleNamespace(name=category) if category else None)


async def test_team_for_channel():
    team = await store.team_for_channel(chan("Toronto Maple Leafs"))
    assert team is not None and team.abbrev == "TOR"
    assert await store.team_for_channel(chan("Hockey")) is None
    assert await store.team_for_channel(chan(None)) is None


async def test_mute_rows(db):
    assert await store.get_mute(db, "TOR", 1) is None
    await store.set_mute(db, "TOR", 1, NOW)
    await store.set_mute(db, "TOR", 1, NOW + timedelta(hours=1))  # extends
    await store.set_mute(db, "EDM", 2, NOW)
    mute = await store.get_mute(db, "TOR", 1)
    assert mute == store.TeamMute("TOR", 1, (NOW + timedelta(hours=1)).isoformat())
    assert [(m.team, m.user_id) for m in await store.all_mutes(db)] == [("EDM", 2), ("TOR", 1)]
    assert await store.remove_mute(db, "TOR", 1)
    assert not await store.remove_mute(db, "TOR", 1)
    assert [m.user_id for m in await store.all_mutes(db)] == [2]


async def test_remute_never_shortens(db):
    week = NOW + timedelta(days=7)
    stored = await store.set_mute(db, "TOR", 1, week, by_server_mod=True)
    assert stored == store.TeamMute("TOR", 1, week.isoformat(), True)
    stored = await store.set_mute(db, "TOR", 1, NOW + timedelta(minutes=1))
    assert stored == store.TeamMute("TOR", 1, week.isoformat(), True)
    later = week + timedelta(seconds=1)
    assert (await store.set_mute(db, "TOR", 1, later)).expires_at == later.isoformat()


async def test_one_open_nomination_per_nominee_enforced_by_db(db):
    import sqlite3

    import pytest

    from vezina.teammods import store

    await store.create_nomination(db, "TOR", 2, 1, NOW)
    with pytest.raises(sqlite3.IntegrityError):
        await store.create_nomination(db, "TOR", 2, 3, NOW)
    assert await store.remove_team_mod(db, 9, "TOR") is False


async def test_button_votes(db):
    nid = await store.create_nomination(db, "TOR", 2, 1, NOW + timedelta(hours=48), now=NOW)
    nom = await store.get_nomination(db, nid)
    assert nom is not None and nom.vote_buttons
    assert await store.cast_vote(db, nid, 10, True)
    assert await store.cast_vote(db, nid, 11, True)
    assert await store.cast_vote(db, nid, 11, False)  # changed their mind
    assert await store.votes(db, nid) == ({10}, {11})
    assert not await store.cast_vote(db, 999, 10, True)  # no such nomination
    await store.set_poll_message(db, nid, 10, 20)
    found = await store.open_nomination_for_message(db, 20)
    assert found is not None and found.id == nid
    assert await store.set_status(db, nid, "failed")
    assert not await store.cast_vote(db, nid, 12, True)  # closed
    assert await store.open_nomination_for_message(db, 20) is None
    await store.clear_votes(db, nid)
    assert await store.votes(db, nid) == (set(), set())


async def test_votes_go_with_their_nomination(db):
    nid = await store.create_nomination(db, "TOR", 2, 1, NOW + timedelta(hours=48), now=NOW)
    await store.cast_vote(db, nid, 10, True)
    await db.execute("DELETE FROM nominations WHERE id = ?", (nid,))  # privacy purge
    assert await db.fetchall("SELECT * FROM nomination_votes") == []
