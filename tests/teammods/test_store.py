from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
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
    assert [m.user_id for m in await store.all_team_mods(db) if m.team == "TOR"] == [3, 5]
    assert await store.all_team_mods(db) == [
        store.TeamMod("EDM", 9),
        store.TeamMod("TOR", 3),
        store.TeamMod("TOR", 5),
    ]
    assert await store.remove_team_mod(db, 5, "TOR")
    assert not await store.remove_team_mod(db, 5, "TOR")
    assert [m.user_id for m in await store.all_team_mods(db) if m.team == "TOR"] == [3]


async def test_cross_team_rows_keep_their_flag(db):
    """One member may moderate several teams; a re-add never flips fan_bound."""
    await store.add_team_mod(db, 5, "TOR")
    await store.add_team_mod(db, 5, "EDM", fan_bound=False)
    await store.add_team_mod(db, 5, "EDM")  # ignored: the row exists
    await store.add_team_mod(db, 5, "TOR", fan_bound=False)  # ignored too
    assert await store.all_team_mods(db) == [
        store.TeamMod("EDM", 5, fan_bound=False),
        store.TeamMod("TOR", 5, fan_bound=True),
    ]
    assert await store.get_team_mod(db, 5, "EDM") == store.TeamMod("EDM", 5, False)
    assert await store.get_team_mod(db, 5, "VGK") is None


async def test_may_moderate(db):
    from vezina.nhl.teams import BY_ABBREV

    tor, edm = BY_ABBREV["TOR"], BY_ABBREV["EDM"]
    leafs_fan = SimpleNamespace(id=5, roles=[SimpleNamespace(name=tor.name)])
    no_role = SimpleNamespace(id=5, roles=[])
    assert not await store.may_moderate(db, leafs_fan, tor)  # no row
    await store.add_team_mod(db, 5, "TOR")
    await store.add_team_mod(db, 5, "EDM", fan_bound=False)
    assert await store.may_moderate(db, leafs_fan, tor)
    assert not await store.may_moderate(db, no_role, tor)  # fan-bound: needs the role
    assert await store.may_moderate(db, leafs_fan, edm)  # cross-team: no role needed
    assert await store.may_moderate(db, no_role, edm)


async def test_set_status_from_a_closed_status(db):
    nid = await store.create_nomination(db, "TOR", 2, 1, NOW, now=NOW)
    assert not await store.set_status(db, nid, "failed", current="passed")  # still open
    assert await store.set_status(db, nid, "passed")
    assert await store.set_status(db, nid, "failed", current="passed")
    nom = await store.get_nomination(db, nid)
    assert nom is not None and nom.status == "failed"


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


def test_team_for_channel():
    team = store.team_for_channel(chan("Toronto Maple Leafs"))
    assert team is not None and team.abbrev == "TOR"
    assert store.team_for_channel(chan("Hockey")) is None
    assert store.team_for_channel(chan(None)) is None
    assert store.team_for_channel(None) is None


def test_team_for_channel_threads_use_their_parent():
    thread = MagicMock(spec=discord.Thread)
    thread.parent = chan("Chicago Blackhawks")
    thread.category = None  # a thread's own category isn't the team's
    team = store.team_for_channel(thread)
    assert team is not None and team.abbrev == "CHI"
    orphan = MagicMock(spec=discord.Thread)
    orphan.parent = None  # parent not cached
    assert store.team_for_channel(orphan) is None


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
    assert await store.cast_vote(db, nid, 10, True, now=NOW)
    assert await store.cast_vote(db, nid, 11, True, now=NOW)
    assert await store.cast_vote(db, nid, 11, False, now=NOW)  # changed their mind
    assert await store.votes(db, nid) == ({10}, {11})
    assert not await store.cast_vote(db, 999, 10, True, now=NOW)  # no such nomination
    await store.set_poll_message(db, nid, 10, 20)
    found = await store.open_nomination_for_message(db, 20)
    assert found is not None and found.id == nid
    assert await store.set_status(db, nid, "failed")
    assert not await store.cast_vote(db, nid, 12, True, now=NOW)  # closed
    assert await store.open_nomination_for_message(db, 20) is None
    await store.clear_votes(db, nid)
    assert await store.votes(db, nid) == (set(), set())


async def test_no_votes_after_the_poll_closes_even_before_the_loop_runs(db):
    closes = NOW + timedelta(hours=48)
    nid = await store.create_nomination(db, "TOR", 2, 1, closes, now=NOW)
    assert await store.cast_vote(db, nid, 10, True, now=closes - timedelta(microseconds=1))
    assert not await store.cast_vote(db, nid, 11, True, now=closes)
    assert not await store.cast_vote(db, nid, 10, False, now=closes + timedelta(minutes=3))
    assert await store.votes(db, nid) == ({10}, set())  # the early vote stands, unchanged


async def test_votes_go_with_their_nomination(db):
    nid = await store.create_nomination(db, "TOR", 2, 1, NOW + timedelta(hours=48), now=NOW)
    await store.cast_vote(db, nid, 10, True, now=NOW)
    await db.execute("DELETE FROM nominations WHERE id = ?", (nid,))  # privacy purge
    assert await db.fetchall("SELECT * FROM nomination_votes") == []
