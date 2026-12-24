import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from tests.fakes import fake_interaction
from vezina.cogs import contracts as cog_mod
from vezina.contracts import players as roster
from vezina.contracts.capwages import parse_player
from vezina.contracts.players import MAX_QUERY_LENGTH, Player, PlayerIndex
from vezina.nhl.teams import TEAMS

FIXTURES = Path(__file__).parent.parent / "fixtures" / "capwages"
QUINN = Player(8480800, "Quinn", "Hughes", "MIN", "D", 43)
JACK = Player(8481559, "Jack", "Hughes", "NJD", "C", 86)


def hughes_record():
    return parse_player(json.loads((FIXTURES / "quinn-hughes.json").read_text()))


@pytest.fixture
def env(db):
    capwages = SimpleNamespace(
        find=AsyncMock(return_value=hughes_record()),
        guess=AsyncMock(return_value=None),
        close=AsyncMock(),
    )
    nhl = SimpleNamespace(roster=AsyncMock())
    bot = SimpleNamespace(db=db, nhl=nhl)
    cog = cog_mod.Contracts(cast(Any, bot), cast(Any, capwages))
    cog.index = PlayerIndex([QUINN, JACK])
    return cog, capwages, nhl


def interaction():
    inter = fake_interaction()
    inter.delete_original_response = AsyncMock()
    return inter


async def run(cog, text):
    inter = interaction()
    await cast(Any, cog.contract.callback)(cog, inter, text)
    return inter


async def test_posts_the_contract_publicly(env):
    cog, capwages, _ = env
    inter = await run(cog, "quinn hughes")
    capwages.find.assert_awaited_once_with(QUINN)
    assert inter.response.deferred == [{"thinking": True}]  # public
    _, kwargs = inter.sent[-1]
    assert kwargs["embed"].title == "Quinn Hughes"
    assert not kwargs.get("ephemeral")


async def test_autocomplete_choice_is_the_nhl_id(env):
    cog, capwages, _ = env
    choices = await cog.player_autocomplete(cast(Any, None), "hughes")
    assert [c.value for c in choices] == [str(JACK.nhl_id), str(QUINN.nhl_id)]
    assert choices[1].name == "Quinn Hughes · MIN · D #43"
    await run(cog, choices[1].value)
    capwages.find.assert_awaited_once_with(QUINN)


def test_player_option_is_length_bounded():
    option = cog_mod.Contracts.contract.get_parameter("player")
    assert option is not None
    assert (option.min_value, option.max_value) == (1, MAX_QUERY_LENGTH)


async def test_autocomplete_searches_only_the_first_max_query_length_characters(env):
    cog, _, _ = env
    cog.index = SimpleNamespace(search=Mock(return_value=[QUINN]))
    choices = await cog.player_autocomplete(cast(Any, None), "quinn hughes" + "x" * 6000)
    text, _ = cog.index.search.call_args.args
    assert len(text) == MAX_QUERY_LENGTH and text.startswith("quinn hughes")
    assert [c.value for c in choices] == [str(QUINN.nhl_id)]


async def test_ambiguous_names_list_the_players_privately(env):
    cog, capwages, _ = env
    inter = await run(cog, "hughes")
    capwages.find.assert_not_awaited()
    content, kwargs = inter.sent[0]
    assert kwargs["ephemeral"] is True
    assert "Quinn Hughes · MIN" in content and "Jack Hughes · NJD" in content


async def test_unknown_names_are_tried_as_typed(env):
    cog, capwages, _ = env
    capwages.guess.return_value = hughes_record()
    inter = await run(cog, "gavin mckenna")
    capwages.guess.assert_awaited_once_with("gavin mckenna")
    assert inter.sent[-1][1]["embed"].title == "Quinn Hughes"


async def test_nothing_found_tells_only_the_caller(env):
    cog, _, _ = env
    inter = await run(cog, "gavin mckenna")
    inter.delete_original_response.assert_awaited_once()
    content, kwargs = inter.sent[-1]
    assert kwargs["ephemeral"] is True and "No NHL player matches" in content


async def test_player_without_a_capwages_page(env):
    cog, capwages, _ = env
    capwages.find.return_value = None
    inter = await run(cog, "quinn hughes")
    assert inter.sent[-1][0] == "CapWages has no contract page for Quinn Hughes."


async def test_capwages_down(env):
    cog, capwages, _ = env
    capwages.find.side_effect = httpx.ConnectError("down")
    inter = await run(cog, "quinn hughes")
    content, kwargs = inter.sent[-1]
    assert content == cog_mod.UNREACHABLE and kwargs["ephemeral"] is True


def roster_data(*players):
    return {
        "forwards": [
            {
                "id": p.nhl_id,
                "firstName": {"default": p.first},
                "lastName": {"default": p.last},
                "positionCode": p.position,
                "sweaterNumber": p.number,
            }
            for p in players
        ]
    }


async def test_rebuild_reads_every_roster_and_stores_it(env, db):
    cog, _, nhl = env
    ids = {t.abbrev: 9_000 + i for i, t in enumerate(TEAMS)}  # hash() can collide
    nhl.roster.side_effect = lambda abbrev: roster_data(
        Player(ids[abbrev], abbrev, "Player", abbrev, "C")
    )
    assert await cog.rebuild_index() == len(TEAMS)
    assert nhl.roster.await_count == len(TEAMS)
    assert QUINN not in cog.index.players  # replaced, not merged
    stored = roster.loads(await db.kv_get(cog_mod.KV_PLAYERS))
    assert len(stored) == len(TEAMS)
    assert await db.kv_get(cog_mod.KV_BUILT)


async def test_a_failed_roster_keeps_that_teams_players(env, db):
    cog, _, nhl = env

    async def roster_of(abbrev):
        if abbrev == "MIN":
            raise httpx.ConnectError("down")
        return roster_data()

    nhl.roster.side_effect = roster_of
    await cog.rebuild_index()
    assert QUINN in cog.index.players and JACK not in cog.index.players
    assert await db.kv_get(cog_mod.KV_BUILT) is None  # retried at the next check


async def test_nothing_read_keeps_the_index(env):
    cog, _, nhl = env
    nhl.roster.side_effect = httpx.ConnectError("down")
    assert await cog.rebuild_index() == 2


async def test_staleness(env, db):
    cog, _, _ = env
    now = datetime(2026, 12, 14, tzinfo=UTC)
    assert await cog.index_is_stale(now)  # never built
    await db.kv_set(cog_mod.KV_BUILT, (now - timedelta(hours=1)).isoformat())
    assert not await cog.index_is_stale(now)
    await db.kv_set(cog_mod.KV_BUILT, (now - timedelta(hours=25)).isoformat())
    assert await cog.index_is_stale(now)
    await db.kv_set(cog_mod.KV_BUILT, "garbage")
    assert await cog.index_is_stale(now)
    await db.kv_set(cog_mod.KV_BUILT, now.isoformat())
    cog.index = PlayerIndex()
    assert await cog.index_is_stale(now)  # empty


async def test_cog_load_restores_the_stored_index(env, db, monkeypatch):
    cog, _, _ = env
    await db.kv_set(cog_mod.KV_PLAYERS, roster.dumps([QUINN]))
    monkeypatch.setattr(cog.keep_index, "start", lambda: None)
    await cog.cog_load()
    assert cog.index.players == (QUINN,)
