import contextlib
import json
import logging
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from tests.fakes import FakeChannel, frozen_datetime, member
from vezina.cogs import parlays as cog_mod
from vezina.config import Config, OddsConfig, ParlaysConfig, WebConfig
from vezina.exile import store as exile_store
from vezina.games import store as games_store
from vezina.nhl.models import ScheduledGame
from vezina.odds import cache as odds_cache
from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote, Usage
from vezina.odds.providers import NHL_FEED, THE_ODDS_API, Fetched, NHLGame
from vezina.odds.service import PROPS_NONE, OddsBoard, OddsService, PropBoard
from vezina.onboarding import store as profiles
from vezina.parlays import placing, store, tree
from vezina.parlays.draft import Draft
from vezina.parlays.example import EXAMPLE_GAMES, ExampleOdds
from vezina.parlays.offers import offer_key, offers, prop_offers
from vezina.parlays.placing import ODDS_MOVED, SLIP_TAKEN
from vezina.parlays.rules import MONEYLINE, OVER, TOTAL, WON, leg_count_error
from vezina.parlays.view import same_game_text
from vezina.services.cooldowns import Cooldown
from vezina.stocks import market
from vezina.stocks import store as stocks
from vezina.web import api, links, shell
from vezina.web.app import API, NOT_FOUND_PAGE, make_app
from vezina.web.limits import RateLimit

A, B = 2026020500, 2026020501  # BOS @ TOR, COL @ MIN
MATTHEWS = 8479318
TOR_ML = f"{A}:ml:TOR:"
BOS_ML = f"{A}:ml:BOS:"
COL_ML = f"{B}:ml:COL:"
WRITE = {api.PAGE_HEADER: "1"}


def matthews_points(start: datetime, fetched: datetime) -> PropQuote:
    e = Event("nhl", str(A), "BOS", "TOR", start, A)
    points = PropPrice(e.event_id, "points", MATTHEWS, "Auston Matthews", OVER, 1.5, 2050, "dk")
    return PropQuote(e, points, fetched)


@pytest.fixture
async def world(db):
    """A bot with the Parlays cog over fake odds two hours before two games,
    member 1 onboarded in the guild with a live link, and the page's client."""
    now = datetime.now(UTC)
    start = now + timedelta(hours=2)
    fetched = now - timedelta(minutes=5)

    def q(game_id, mkt, outcome, point, odds):
        away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
        event = Event("nhl", str(game_id), away, home, start, game_id)
        return Quote(event, Price(event.event_id, mkt, outcome, point, odds, "dk"), fetched)

    quotes = (
        q(A, MONEYLINE, "BOS", None, 2300),
        q(A, MONEYLINE, "TOR", None, 1666),
        q(A, TOTAL, OVER, 6.5, 1909),
        q(A, TOTAL, "under", 6.5, 1909),
        q(B, MONEYLINE, "COL", None, 1800),
        q(B, MONEYLINE, "MIN", None, 2050),
    )
    prop = matthews_points(start, fetched)
    cached: list[PropQuote] = []  # the props fetched so far (OddsService's cache)

    async def fresh_props(game, now=None):
        cached[:] = [prop]
        return PropBoard(game.game_id, (prop,), fetched, None)

    odds = SimpleNamespace(
        close=AsyncMock(),
        fresh_quotes=AsyncMock(return_value=OddsBoard(quotes, fetched, None)),
        props_offered=lambda: True,
        prop_quotes=AsyncMock(side_effect=lambda now, game_id=None: list(cached)),
        fresh_props=AsyncMock(side_effect=fresh_props),
        bet_games=AsyncMock(
            return_value=[NHLGame(A, "BOS", "TOR", start), NHLGame(B, "COL", "MIN", start)]
        ),
        game_players=AsyncMock(return_value=None),
    )
    schedule = [
        ScheduledGame(A, "BOS", "TOR", start, "FUT"),
        ScheduledGame(B, "COL", "MIN", start, "FUT"),
    ]
    channel = FakeChannel("the-books", cid=77, no_pings=True)
    members = {1: member(1)}
    guild = SimpleNamespace(get_member=members.get, text_channels=[channel], chunked=True)
    cogs: dict[str, Any] = {}
    bot: Any = SimpleNamespace(
        db=db,
        config=Config(
            parlays=ParlaysConfig(enabled=True),
            web=WebConfig(enabled=True, public_url="https://bets.example.com"),
        ),
        nhl=SimpleNamespace(schedule=AsyncMock(return_value=schedule)),
        journal=MagicMock(),
        guilds=[guild],
        get_guild=lambda gid: guild,
        get_cog=cogs.get,
        is_ready=lambda: True,
    )
    cog = cog_mod.Parlays(bot, odds=cast(Any, odds))
    cog.placing = Cooldown(timedelta(0))  # the shared cooldown has its own test
    cogs["Parlays"] = cog
    await profiles.assume_defaults(db, 1)
    await profiles.complete_onboarding(db, 1)
    token = await links.create(db, 1, now, 24)
    app = make_app(bot)
    async with TestClient(TestServer(app)) as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            bot=bot,
            cog=cog,
            db=db,
            odds=odds,
            channel=channel,
            members=members,
            token=token,
            prop_key=offer_key(A, prop_offers([prop])[0].selection),
            offered=offers(quotes),
            start=start,
            schedule=schedule,
            guild=guild,
        )


async def get(world, path: str = "state", token: str | None = None):
    return await world.client.get(f"/{token or world.token}/api/{path}")


async def put(world, draft: dict, version: int, token: str | None = None):
    return await world.client.put(
        f"/{token or world.token}/api/draft",
        json={"draft": draft, "version": version},
        headers=WRITE,
    )


async def place(world, version: int, odds: list[int], public: bool = False, token=None):
    return await world.client.post(
        f"/{token or world.token}/api/place",
        json={"version": version, "public": public, "odds": odds},
        headers=WRITE,
    )


def draft(*legs: str, stake: int | None = 10, public: bool = False) -> dict:
    return {"legs": list(legs), "stake": stake, "public": public}


async def saved(world, *legs: str, stake: int | None = 10) -> dict:
    response = await put(world, draft(*legs, stake=stake), (await link(world)).version)
    assert response.status == 200
    return await response.json()


async def link(world, token: str | None = None) -> links.BetLink:
    found = await links.lookup(world.db, token or world.token, datetime.now(UTC))
    assert found is not None
    return found


async def bets(world) -> list:
    return await store.open_for(world.db, 1)


async def cash(world) -> int:
    return (await stocks.account(world.db, 1)).cash


# ---- the shell and the 404s ---------------------------------------------------------


def embedded(page: str) -> dict:
    """The data the page's shell embeds (vezina.web.shell)."""
    start = page.index(f'id="{shell.STATE_ID}">') + len(f'id="{shell.STATE_ID}">')
    return json.loads(page[start : page.index("</script>", start)])


async def test_a_live_link_gets_the_page_with_its_state(world):
    await saved(world, TOR_ML)
    response = await world.client.get(f"/{world.token}")
    assert response.status == 200
    assert response.content_type == "text/html"
    assert response.headers["Cache-Control"] == "no-store"
    assert "Content-Security-Policy" in response.headers
    page = await response.text()
    assert '<script src="/static/page.js" defer></script>' in page
    # the state GET state answers, so the page draws without asking
    assert embedded(page) == {"state": await (await get(world)).json()}


async def test_a_placed_links_page_embeds_the_bet(world):
    state = await saved(world, TOR_ML)
    odds = [leg["odds_milli"] for leg in state["slip"]["legs"]]
    assert (await place(world, state["version"], odds)).status == 200
    page = await (await world.client.get(f"/{world.token}")).text()
    data = embedded(page)["state"]
    assert data["draft"] is None and data["bet"]["kind"] == "Game bet"
    assert [leg["status"] for leg in data["bet"]["legs"]] == ["open"]


async def test_the_page_says_when_betting_is_off(world):
    world.bot.get_cog = lambda name: None  # no Parlays cog
    response = await world.client.get(f"/{world.token}")
    assert response.status == 200
    assert embedded(await response.text()) == {"error": api.BETTING_OFF}


async def test_a_members_name_cant_end_the_embedded_state(world):
    world.members[1].display_name = "</script><script>alert(1)</script>"
    page = await (await world.client.get(f"/{world.token}")).text()
    assert page.count("</script>") == 2  # the state's and page.js's, nothing else
    assert embedded(page)["state"]["member"]["name"] == "</script><script>alert(1)</script>"


async def dead_link(world, how: str) -> str:
    now = datetime.now(UTC)
    if how == "not a token":
        return "jifojwoi"
    if how == "unknown":
        return links.new_token()
    if how == "expired":
        return await links.create(world.db, 1, now - timedelta(hours=25), 24)
    if how == "revoked":
        await links.revoke(world.db, world.token)
    elif how == "left the guild":
        world.members.clear()
    elif how == "exiled":
        await exile_store.add(world.db, 1, "spam", None)
    elif how == "exiled role":
        world.members[1] = member(1, world.bot.config.roles.exiled)
    return world.token


@pytest.mark.parametrize(
    "how",
    ["not a token", "unknown", "expired", "revoked", "left the guild", "exiled", "exiled role"],
)
async def test_a_dead_link_is_the_plain_404_everywhere(world, how):
    token = await dead_link(world, how)
    requests = [
        world.client.get(f"/{token}"),
        world.client.get(f"/{token}/api/state"),
        world.client.get(f"/{token}/api/games"),
        world.client.get(f"/{token}/api/games/{A}/props"),
        world.client.put(
            f"/{token}/api/draft", json={"draft": draft(), "version": 0}, headers=WRITE
        ),
        world.client.post(
            f"/{token}/api/place", json={"version": 0, "public": False, "odds": []}, headers=WRITE
        ),
    ]
    for request in requests:
        response = await request
        assert response.status == 404
        assert await response.text() == NOT_FOUND_PAGE
    world.odds.fresh_props.assert_not_awaited()


def uncached(world, how: str) -> None:
    """The guild's members not all cached yet: the bot starting, or after a
    gateway session reset (the guild gone from the cache, then chunked again)."""
    world.members.clear()  # the owner isn't in the cache
    if how == "no guild":
        world.bot.guilds = []
    elif how == "not chunked":
        world.guild.chunked = False
    else:
        world.bot.is_ready = lambda: False


@pytest.mark.parametrize("how", ["no guild", "not chunked", "not ready"])
async def test_a_live_link_says_the_bot_is_starting_until_the_guild_is_cached(world, how):
    uncached(world, how)
    response = await get(world)
    assert response.status == 503 and (await response.json()) == {"error": api.STARTING}
    saving = await put(world, draft(TOR_ML), 0)
    assert saving.status == 503 and (await saving.json()) == {"error": api.STARTING}
    page = await world.client.get(f"/{world.token}")
    assert page.status == 503 and page.content_type == "text/html"
    assert embedded(await page.text()) == {"error": api.STARTING}
    # the link keeps its draft; a dead one is still the plain 404
    assert (await link(world)).version == 0
    assert (await world.client.get(f"/{links.new_token()}/api/state")).status == 404


async def test_starting_answers_count_against_the_ip(world):
    uncached(world, "not chunked")
    world.app[API].per_ip = RateLimit(1, 0.01)
    assert (await get(world)).status == 503
    assert (await get(world)).status == 429


async def test_a_member_who_left_is_the_404_once_the_guild_is_cached(world):
    world.members.clear()
    response = await get(world)
    assert response.status == 404 and await response.text() == NOT_FOUND_PAGE


# ---- state ----------------------------------------------------------------------------


async def test_a_new_links_state_is_an_empty_slip(world):
    response = await get(world)
    assert response.status == 200
    state = await response.json()
    assert state["member"] == {"name": "user1", "cash": market.STARTING}
    assert state["version"] == links.NEW_VERSION
    assert state["limits"] == {"max_legs": 10, "max_stake": ParlaysConfig().max_stake}
    assert state["draft"] == {"legs": [], "stake": None, "public": False}
    assert state["slip"]["legs"] == [] and state["slip"]["kind"] is None
    assert state["slip"]["payout"] is None and state["bet"] is None and state["problem"] is None


async def test_a_saved_draft_is_priced_leg_by_leg(world):
    response = await put(world, draft(TOR_ML, COL_ML), 0)
    assert response.status == 200
    state = await response.json()
    assert state["version"] == 1
    slip = state["slip"]
    assert slip["kind"] == "2-leg parlay" and slip["same_game"] is None
    assert [leg["title"] for leg in slip["legs"]] == [
        "BOS @ TOR: TOR moneyline",
        "COL @ MIN: COL moneyline",
    ]
    assert [leg["odds_text"] for leg in slip["legs"]] == ["-150 (1.666)", "-125 (1.80)"]
    assert [leg["cashout"] for leg in slip["legs"]] == [16, 29]  # the running cashout
    assert [leg["refusal"] for leg in slip["legs"]] == [None, None]
    assert slip["payout"] == 29 and slip["odds_text"] == "+200 (2.998)"
    found = await link(world)
    assert found.draft == Draft((TOR_ML, COL_ML), 10) and found.version == 1
    assert (await (await get(world)).json()) == state  # GET state says the same


async def test_refused_legs_say_why_in_the_panels_words(world):
    gone = "2026020599:ml:NYR:"
    response = await put(world, draft(TOR_ML, BOS_ML, gone), 0)
    slip = (await response.json())["slip"]
    _, refused = tree.draft_legs(Draft((TOR_ML, BOS_ML, gone)), world.offered, datetime.now(UTC))
    assert [leg["refusal"] for leg in slip["legs"]] == [None, refused[1], tree.GONE_OFF_OFFER]
    assert [leg["cashout"] for leg in slip["legs"]] == [16, None, None]
    assert slip["legs"][2]["title"] == "NYR moneyline" and slip["legs"][2]["odds_milli"] is None
    assert slip["kind"] == "Game bet" and slip["payout"] == 16


async def test_a_same_game_parlay_shows_its_trim_and_trimmed_cashouts(world):
    await get(world, f"games/{A}/props")  # the props fetched, as the page does
    response = await put(world, draft(TOR_ML, world.prop_key, stake=100), 0)
    slip = (await response.json())["slip"]
    assert slip["kind"] == "Same game parlay"
    assert slip["same_game"] == {"text": same_game_text([1666, 2050], 850)}
    assert [leg["cashout"] for leg in slip["legs"]] == [166, 290]
    assert slip["payout"] == 290  # what placing would store (test_placing)


# ---- saving -----------------------------------------------------------------------


async def test_a_save_on_an_old_version_gets_the_links_state(world):
    await links.save_draft(world.db, world.token, Draft((COL_ML,), 5), 0, datetime.now(UTC))
    response = await put(world, draft(TOR_ML), 0)  # the page read version 0
    assert response.status == 409
    body = await response.json()
    assert body["error"] == api.SLIP_CHANGED
    assert body["state"]["version"] == 1
    assert body["state"]["draft"] == {"legs": [COL_ML], "stake": 5, "public": False}
    assert (await link(world)).draft == Draft((COL_ML,), 5)


@pytest.mark.parametrize(
    ("sent", "status", "error"),
    [
        ({"draft": draft(stake=0), "version": 0}, 422, api.BAD_STAKE),
        ({"draft": draft(stake=True), "version": 0}, 422, api.BAD_STAKE),
        ({"draft": draft(*[TOR_ML] * 11), "version": 0}, 422, None),
        ({"draft": {"legs": [1], "stake": 1, "public": False}, "version": 0}, 400, None),
        ({"draft": draft(), "version": "0"}, 400, None),
        ({"draft": draft(), "version": -1}, 400, None),
        ({"draft": draft(), "version": 10**30}, 400, None),  # past SQLite's integers
        ({"draft": [], "version": 0}, 400, None),
        ([], 400, None),
    ],
)
async def test_a_draft_that_isnt_one_is_refused(world, sent, status, error):
    response = await world.client.put(f"/{world.token}/api/draft", json=sent, headers=WRITE)
    assert response.status == status
    text = (await response.json())["error"]
    if status == 400:
        assert text == api.BAD_REQUEST
    elif error is None:
        assert text == "A slip can have at most 10 legs; this one has 11."
    else:
        assert text == error
    assert (await link(world)).version == 0


async def test_a_draft_longer_than_a_lowered_max_legs_can_shrink_but_not_grow(world):
    await saved(world, TOR_ML, COL_ML, BOS_ML)
    config = world.bot.config
    world.bot.config = dc_replace(config, parlays=dc_replace(config.parlays, max_legs=1))
    grown = await put(world, draft(TOR_ML, COL_ML, BOS_ML, f"{B}:ml:MIN:"), 1)
    assert grown.status == 422
    assert (await grown.json())["error"] == leg_count_error(4, 1)
    restaked = await put(world, draft(TOR_ML, COL_ML, BOS_ML, stake=20), 1)
    assert restaked.status == 200  # not longer than it was
    shrunk = await put(world, draft(TOR_ML, COL_ML), 2)
    assert shrunk.status == 200
    assert (await link(world)).draft == Draft((TOR_ML, COL_ML), 10)
    response = await place(world, 3, [1666, 1800])  # placing still enforces it
    too_long = leg_count_error(2, 1)
    assert response.status == 422 and too_long is not None
    assert (await response.json())["error"].endswith(too_long)
    assert await bets(world) == []


# ---- games and props ------------------------------------------------------------------


def by_id(games: list[dict]) -> dict[int, dict]:
    return {game["id"]: game for game in games}


async def test_an_empty_slips_games_are_all_first_legs(world):
    body = await (await get(world, "games")).json()
    assert set(body) == {"games", "problem"}
    games = by_id(body["games"])
    assert [game["id"] for game in body["games"]] == [A, B]
    assert games[A]["title"].startswith("BOS @ TOR · ") and games[A]["branch"] == "first"
    assert (games[A]["away"], games[A]["home"]) == ("BOS", "TOR")
    assert [t["key"] for t in games[A]["bet_types"]] == [MONEYLINE, TOTAL, tree.PROPS]
    assert [t["name"] for t in games[A]["bet_types"]] == ["Winner", "Total goals", "Player bets"]
    assert all(set(t) == {"key", "name"} for t in games[A]["bet_types"])  # no description
    assert [s["key"] for s in games[A]["sides"][MONEYLINE]] == [BOS_ML, TOR_ML]
    assert games[A]["sides"][MONEYLINE][1]["label"] == "TOR moneyline -150 (1.666)"
    assert list(games[B]["sides"]) == [MONEYLINE]


async def test_a_one_leg_slip_branches_to_a_parlay_or_its_own_game(world):
    await saved(world, TOR_ML)
    body = await (await get(world, "games")).json()
    games = by_id(body["games"])
    assert games[A]["branch"] == "same_game"
    # one game bet per same game parlay: only player bets are left on it
    assert [t["key"] for t in games[A]["bet_types"]] == [tree.PROPS] and games[A]["sides"] == {}
    assert games[B]["branch"] == "parlay"


async def test_a_player_bets_own_game_grows_by_player_bets_only(world):
    """vezina-kv6 (tree.adds): its game bets are never offered on the slip's
    game, though placing would take one."""
    await get(world, f"games/{A}/props")
    await saved(world, world.prop_key)
    games = by_id((await (await get(world, "games")).json())["games"])
    assert games[A]["branch"] == "same_game" and games[A]["sides"] == {}
    assert [t["key"] for t in games[A]["bet_types"]] == [tree.PROPS]


async def test_a_parlay_on_every_game_can_take_no_leg(world):
    await saved(world, TOR_ML, COL_ML)
    body = await (await get(world, "games")).json()
    assert all(game["branch"] is None and game["bet_types"] == [] for game in body["games"])


# ---- a parlay across games over the real odds service (vezina-8jl) --------------------


@dataclass
class ScriptedSource:
    """An odds source answering `events` priced (moneylines), its calls counted."""

    name: str
    metered: bool
    events: tuple[Event, ...]
    cost: int = 0
    calls: list[list[NHLGame]] = field(default_factory=list)

    def available(self) -> str | None:
        return None

    async def fetch(self, games) -> Fetched:
        self.calls.append(list(games))
        prices = tuple(
            Price(e.event_id, MONEYLINE, team, None, 1900, "book")
            for e in self.events
            for team in (e.away, e.home)
        )
        return Fetched(self.name, "/odds", Usage(self.cost, None, None), self.events, prices)

    async def close(self) -> None:
        pass


@contextlib.asynccontextmanager
async def page_over(db, odds_db, odds: OddsService):
    """The page's client for member 1's live link, the Parlays cog over `odds`;
    `odds_db` closed after, a failure too (its thread would keep pytest from
    exiting)."""
    try:
        async with _page_client(db, odds) as page:
            yield page
    finally:
        await odds_db.close()


@contextlib.asynccontextmanager
async def _page_client(db, odds: OddsService):
    members = {1: member(1)}
    guild = SimpleNamespace(get_member=members.get, text_channels=[], chunked=True)
    cogs: dict[str, Any] = {}
    bot: Any = SimpleNamespace(
        db=db,
        config=Config(
            parlays=ParlaysConfig(enabled=True),
            web=WebConfig(enabled=True, public_url="https://bets.example.com"),
        ),
        nhl=SimpleNamespace(schedule=AsyncMock(return_value=[])),
        journal=MagicMock(),
        guilds=[guild],
        get_guild=lambda gid: guild,
        get_cog=cogs.get,
        is_ready=lambda: True,
    )
    cogs["Parlays"] = cog_mod.Parlays(bot, odds=odds)
    await profiles.assume_defaults(db, 1)
    await profiles.complete_onboarding(db, 1)
    token = await links.create(db, 1, datetime.now(UTC), 24)
    async with TestClient(TestServer(make_app(bot))) as client:
        yield SimpleNamespace(client=client, db=db, token=token)


def first_moneyline(game: dict) -> str:
    return game["sides"][MONEYLINE][0]["key"]


async def test_a_one_leg_slip_on_an_example_game_adds_a_leg_on_another(db):
    odds_db = await odds_cache.open_cache(":memory:")
    config = Config(parlays=ParlaysConfig(enabled=True))
    odds = ExampleOdds(config, db, odds_db, {NHL_FEED: ScriptedSource(NHL_FEED, False, ())})
    async with page_over(db, odds_db, odds) as page:
        body = await (await get(page, "games")).json()
        examples = [g.game_id for g in EXAMPLE_GAMES]
        assert [game["id"] for game in body["games"]] == examples
        first = body["games"][0]
        await saved(page, first_moneyline(first))
        body = await (await get(page, "games")).json()
        branches = [game["branch"] for game in body["games"]]
        assert branches == ["same_game", "parlay", "parlay"]
        state = await saved(page, first_moneyline(first), first_moneyline(body["games"][1]))
        assert state["slip"]["kind"] == "2-leg parlay"
        assert [leg["refusal"] for leg in state["slip"]["legs"]] == [None, None]


async def test_todays_games_are_offered_when_the_feed_lists_only_started_ones(db):
    """The NHL feed's morning (vezina-8jl): its fresh prices are the day
    before's games', all started; today's were priced hours ago by the
    fallback, which the page's request calls again."""
    now = datetime.now(UTC)
    start, yesterday = now + timedelta(hours=2), now - timedelta(hours=20)
    for game_id, away, home, at in ((A, "BOS", "TOR", start), (B, "COL", "MIN", start)):
        await games_store.upsert(db, ScheduledGame(game_id, away, home, at, "FUT"))
    started = Event(NHL_FEED, "y", "NYR", "STL", yesterday, A - 9)
    await games_store.upsert(db, ScheduledGame(A - 9, "NYR", "STL", yesterday, "OFF"))
    today = (
        Event(THE_ODDS_API, "a", "BOS", "TOR", start, A),
        Event(THE_ODDS_API, "b", "COL", "MIN", start, B),
    )
    feed = ScriptedSource(NHL_FEED, False, (started,))
    paid = ScriptedSource(THE_ODDS_API, True, today, cost=3)
    odds_db = await odds_cache.open_cache(":memory:")
    for source, at in ((paid, now - timedelta(hours=7)), (feed, now - timedelta(minutes=5))):
        fetched = await source.fetch([])
        await odds_cache.save_fetch(
            odds_db,
            source.name,
            at=at,
            endpoint="/odds",
            markets=fetched.markets,
            usage=fetched.usage,
            events=fetched.events,
            prices=fetched.prices,
        )
    config = Config(
        odds=OddsConfig(fallback=THE_ODDS_API, api_key="k"),
        parlays=ParlaysConfig(enabled=True, bet_max_age_minutes=60),
    )
    odds = OddsService(config, db, odds_db, {NHL_FEED: feed, THE_ODDS_API: paid})
    async with page_over(db, odds_db, odds) as page:
        body = await (await get(page, "games")).json()
        assert [game["id"] for game in body["games"]] == [A, B] and body["problem"] is None
        assert (len(feed.calls), len(paid.calls)) == (1, 2)  # the fallback, on demand
        await saved(page, first_moneyline(body["games"][0]))
        body = await (await get(page, "games")).json()
        assert by_id(body["games"])[B]["branch"] == "parlay"
        assert len(paid.calls) == 2  # fresh now: no other call


async def test_props_are_fetched_through_fresh_props_for_a_game_the_slip_can_take(world):
    response = await get(world, f"games/{A}/props")
    assert response.status == 200
    body = await response.json()
    [prop] = body["props"]
    assert body["problem"] is None
    assert prop["key"] == world.prop_key and prop["player"] == "Auston Matthews"
    assert prop["market_name"] == "Points" and prop["label"] == "Over 1.5 points +105 (2.05)"
    assert prop["odds_text"] == "+105 (2.05)"
    world.odds.fresh_props.assert_awaited_once()


async def test_props_refusal_texts_are_the_odds_services(world):
    world.odds.fresh_props.side_effect = None
    world.odds.fresh_props.return_value = PropBoard(A, (), None, PROPS_NONE)
    body = await (await get(world, f"games/{A}/props")).json()
    assert body == {"props": [], "problem": PROPS_NONE}


async def test_a_player_bet_leg_stays_placeable_past_the_props_cache(world):
    await get(world, f"games/{A}/props")
    await saved(world, world.prop_key)
    # an hour on: the props cache reads nothing ([parlays] bet_max_age_minutes)
    world.odds.prop_quotes.side_effect = lambda now, game_id=None: []
    world.odds.fresh_props.reset_mock()
    state = await (await get(world)).json()
    [leg] = state["slip"]["legs"]
    assert leg["refusal"] is None and leg["odds_milli"] == 2050  # refreshed as placing does
    world.odds.fresh_props.assert_awaited()  # its window, budget and pacing
    games = by_id((await (await get(world, "games")).json())["games"])
    assert games[A]["branch"] == "same_game"
    response = await place(world, state["version"], [2050])
    assert response.status == 200
    [placed] = await bets(world)
    assert placed.kind == "Player bet"


async def test_a_slip_without_player_bets_fetches_no_props(world):
    await saved(world, TOR_ML)
    await get(world)
    assert (await place(world, 1, [1666])).status == 200
    world.odds.fresh_props.assert_not_awaited()


async def test_no_props_are_fetched_for_a_game_the_slip_cant_take(world):
    await saved(world, TOR_ML, COL_ML)
    response = await get(world, f"games/{A}/props")
    assert response.status == 422
    assert (await response.json()) == {"error": api.NOT_ADDABLE}
    world.odds.fresh_props.assert_not_awaited()


# ---- placing ------------------------------------------------------------------------


async def test_placing_a_public_bet_posts_it_in_the_books_and_shows_the_bet(world):
    await saved(world, TOR_ML)
    response = await place(world, 1, [1666], public=True)
    assert response.status == 200
    body = await response.json()
    [placed] = await bets(world)
    assert body["message"] == f"Placed: game bet #{placed.id}. Its slip is posted in #the-books."
    bet = body["state"]["bet"]
    assert bet["id"] == placed.id and bet["kind"] == "Game bet" and bet["status"] == "open"
    assert bet["payout_if_won"] == 16 and bet["result"] == "Open - Pays 16 points"
    assert [leg["status"] for leg in bet["legs"]] == ["open"]
    assert body["state"]["draft"] is None and body["state"]["slip"] is None
    assert (await link(world)).parlay_id == placed.id  # the same link shows the bet
    [message] = world.channel.messages.values()
    assert world.token not in str(message.embed.to_dict())
    assert world.token not in str(world.bot.journal.mock_calls)
    assert await cash(world) == market.STARTING - 10


async def test_a_private_bet_is_not_posted(world):
    await saved(world, TOR_ML)
    body = await (await place(world, 1, [1666])).json()
    [placed] = await bets(world)
    assert body["message"] == f"Placed: game bet #{placed.id}."
    assert world.channel.messages == {}


async def test_a_link_places_one_bet(world):
    await saved(world, TOR_ML)
    assert (await place(world, 1, [1666])).status == 200
    again = await place(world, 2, [1666])
    assert again.status == 409
    body = await again.json()
    assert body["error"] == api.ALREADY_PLACED and body["state"]["bet"] is not None
    saving = await put(world, draft(COL_ML), 2)
    assert saving.status == 409 and (await saving.json())["error"] == api.ALREADY_PLACED
    assert len(await bets(world)) == 1 and await cash(world) == market.STARTING - 10


async def test_moved_odds_place_nothing_and_show_the_slip_repriced(world):
    await saved(world, TOR_ML)
    response = await place(world, 1, [1700])  # the page showed older odds
    assert response.status == 409
    body = await response.json()
    assert body["error"] == ODDS_MOVED
    assert body["state"]["slip"]["legs"][0]["odds_milli"] == 1666
    assert await bets(world) == []


async def test_a_stale_version_places_nothing(world):
    await saved(world, TOR_ML)
    await links.save_draft(world.db, world.token, Draft((COL_ML,), 10), 1, datetime.now(UTC))
    response = await place(world, 1, [1666])
    assert response.status == 409
    body = await response.json()
    assert body["error"] == api.SLIP_CHANGED and body["state"]["draft"]["legs"] == [COL_ML]
    assert await bets(world) == []


async def test_a_leg_off_the_offer_places_nothing(world):
    await saved(world, TOR_ML)
    world.odds.fresh_quotes.return_value = OddsBoard((), None, None)  # off the offer
    response = await place(world, 1, [1666])
    assert response.status == 409
    body = await response.json()
    assert body["error"] == f"Not placed: TOR moneyline: {tree.GONE_OFF_OFFER}"
    assert body["state"]["slip"]["legs"][0]["refusal"] == tree.GONE_OFF_OFFER
    assert await bets(world) == []


async def test_a_leg_whose_game_the_nhl_lists_as_started_places_nothing(world):
    await saved(world, TOR_ML)
    world.schedule[0] = ScheduledGame(A, "BOS", "TOR", world.start, "LIVE")  # before the odds'
    response = await place(world, 1, [1666])
    assert response.status == 409
    body = await response.json()
    assert body["error"] == f"Not placed: TOR moneyline: {tree.GONE_OFF_OFFER}"
    assert body["state"]["slip"]["legs"][0]["refusal"] == tree.GONE_OFF_OFFER
    assert await bets(world) == [] and await cash(world) == market.STARTING


async def test_a_game_that_starts_while_placing_places_nothing(world, monkeypatch):
    """The page's checks pass before puck drop; placing's clock, read again
    just before storing, is past it (placing.Betting.clock)."""
    await saved(world, TOR_ML)
    monkeypatch.setattr(placing, "datetime", frozen_datetime(world.start))
    response = await place(world, 1, [1666])
    assert response.status == 409
    body = await response.json()
    assert body["error"] == "Not placed: BOS @ TOR has already started: bets close at puck drop."
    assert await bets(world) == [] and await cash(world) == market.STARTING
    assert (await link(world)).parlay_id is None


async def test_the_games_and_the_draft_leave_out_a_game_the_nhl_has_started(world):
    world.schedule[1] = ScheduledGame(B, "COL", "MIN", datetime.now(UTC), "FUT")  # its puck drop
    body = await (await get(world, "games")).json()
    assert [game["id"] for game in body["games"]] == [A]
    state = await saved(world, TOR_ML, COL_ML)
    refusals = [leg["refusal"] for leg in state["slip"]["legs"]]
    assert refusals == [None, tree.GONE_OFF_OFFER]


async def test_a_player_bet_on_a_game_the_nhl_has_started_isnt_kept(world):
    await get(world, f"games/{A}/props")
    world.schedule[0] = ScheduledGame(A, "BOS", "TOR", world.start, "LIVE")
    state = await saved(world, world.prop_key)  # its props refreshed as placing does
    assert [leg["refusal"] for leg in state["slip"]["legs"]] == [tree.GONE_OFF_OFFER]
    world.odds.fresh_props.assert_awaited()


async def test_a_stake_the_rules_refuse_is_a_422_with_placings_text(world):
    await saved(world, TOR_ML, stake=market.STARTING + 1)
    response = await place(world, 1, [1666])
    assert response.status == 422
    body = await response.json()
    assert body["error"].startswith("Not placed:") and body["state"]["slip"] is not None
    assert await bets(world) == []


@pytest.mark.parametrize(
    ("legs", "stake", "error"), [((), 10, api.EMPTY_SLIP), ((TOR_ML,), None, api.NO_STAKE)]
)
async def test_an_empty_or_unstaked_slip_places_nothing(world, legs, stake, error):
    await saved(world, *legs, stake=stake)
    response = await place(world, 1, [1666] * len(legs))
    assert response.status == 422 and (await response.json()) == {"error": error}


async def test_one_placing_every_15_s_across_the_members_links(world):
    world.cog.placing = Cooldown(timedelta(seconds=15))
    other = await links.create(world.db, 1, datetime.now(UTC), 24)
    await saved(world, TOR_ML)
    response = await put(world, draft(COL_ML), 0, token=other)
    assert response.status == 200
    assert (await place(world, 1, [1666])).status == 200
    refused = await place(world, 1, [1800], token=other)
    assert refused.status == 422
    assert (await refused.json())["error"].startswith("Slow down: you can use that again in")
    assert len(await bets(world)) == 1


async def test_a_claim_refused_meanwhile_places_nothing(world, monkeypatch):
    await saved(world, TOR_ML)

    def refusing(*args: Any):
        async def attach_bet(parlay_id: int) -> bool:
            return False

        return attach_bet

    monkeypatch.setattr(links, "claim", refusing)
    response = await place(world, 1, [1666])
    assert response.status == 409 and (await response.json())["error"] == SLIP_TAKEN
    assert await bets(world) == [] and await cash(world) == market.STARTING


async def test_a_placed_bets_legs_show_their_grades(world):
    await saved(world, TOR_ML)
    await place(world, 1, [1666])
    [placed] = await bets(world)
    await store.grade_leg(world.db, placed.id, 1, WON, at=datetime.now(UTC))
    await store.settle(world.db, placed.id, at=datetime.now(UTC))
    bet = (await (await get(world)).json())["bet"]
    assert bet["status"] == WON and [leg["status"] for leg in bet["legs"]] == [WON]
    assert bet["result"] == "Won: paid 16 points (+6)"
    assert bet["legs"][0]["title"] == "BOS @ TOR: TOR moneyline"


# ---- the writes' guards ---------------------------------------------------------------


async def test_a_write_without_the_page_header_is_refused(world):
    response = await world.client.put(
        f"/{world.token}/api/draft", json={"draft": draft(TOR_ML), "version": 0}
    )
    assert response.status == 403
    assert (await response.json()) == {"error": api.NOT_FROM_PAGE}
    assert (await link(world)).version == 0


async def test_a_write_that_isnt_json_is_refused(world):
    response = await world.client.post(
        f"/{world.token}/api/place",
        data='{"version": 0, "public": false, "odds": []}',
        headers={**WRITE, "Content-Type": "text/plain"},
    )
    assert response.status == 415
    assert (await response.json()) == {"error": api.BAD_REQUEST}
    form = await world.client.put(f"/{world.token}/api/draft", data={"a": "b"}, headers=WRITE)
    assert form.status == 415


async def test_unreadable_json_is_a_400(world):
    response = await world.client.put(
        f"/{world.token}/api/draft",
        data=b"{not json",
        headers={**WRITE, "Content-Type": "application/json"},
    )
    assert response.status == 400 and (await response.json()) == {"error": api.BAD_REQUEST}


async def test_json_nested_too_deep_is_a_400_not_a_failure(world, caplog):
    nested = b'{"draft": ' + b"[" * 12000  # under MAX_BODY; json.loads recurses past the limit
    with caplog.at_level(logging.ERROR):
        response = await world.client.put(
            f"/{world.token}/api/draft",
            data=nested,
            headers={**WRITE, "Content-Type": "application/json"},
        )
    assert response.status == 400 and (await response.json()) == {"error": api.BAD_REQUEST}
    assert "Traceback" not in caplog.text and "failed" not in caplog.text


async def test_a_version_too_large_to_store_is_a_400(world, caplog):
    await saved(world, TOR_ML)
    response = await place(world, 2**63, [1666])
    assert response.status == 400 and (await response.json()) == {"error": api.BAD_REQUEST}
    assert "Traceback" not in caplog.text and await bets(world) == []


async def test_a_body_over_the_limit_is_a_413(world):
    big = {"draft": draft(TOR_ML), "version": 0, "padding": "x" * api.MAX_BODY}
    response = await world.client.put(f"/{world.token}/api/draft", json=big, headers=WRITE)
    assert response.status == 413
    assert (await response.json()) == {"error": api.TOO_LARGE}
    assert (await link(world)).version == 0


async def test_writes_have_no_cors_answer(world):
    response = await world.client.options(
        f"/{world.token}/api/draft",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "PUT"},
    )
    assert response.status == 405
    assert "Access-Control-Allow-Origin" not in response.headers


async def test_a_link_past_its_rate_limit_waits(world):
    world.app[API].per_link = RateLimit(2, 0.01)
    assert (await get(world)).status == 200
    assert (await get(world)).status == 200
    response = await get(world)
    assert response.status == 429
    assert (await response.json()) == {"error": api.SLOW_DOWN}
    assert int(response.headers["Retry-After"]) >= 1
    other = await links.create(world.db, 1, datetime.now(UTC), 24)
    assert (await get(world, token=other)).status == 200  # another link isn't held back


async def test_only_paths_that_find_no_link_count_against_the_ip(world):
    world.app[API].per_ip = RateLimit(2, 0.01)
    for _ in range(3):  # a live link isn't charged to the (proxy's) IP
        assert (await get(world)).status == 200
    assert (await world.client.get("/wp-login.php")).status == 404
    assert (await world.client.get(f"/{links.new_token()}/api/state")).status == 404
    response = await world.client.get(f"/{links.new_token()}/api/games")  # past the limit
    assert response.status == 429 and (await response.json()) == {"error": api.SLOW_DOWN}
    page = await world.client.get("/.env")  # a navigation: the page, never raw JSON
    assert page.status == 429 and embedded(await page.text()) == {"error": api.SLOW_DOWN}
    assert (await get(world)).status == 200  # the members' links still work
    assert (await world.client.get(f"/{world.token}")).status == 200


async def test_a_failure_is_logged_without_the_token(world, monkeypatch, caplog):
    monkeypatch.setattr(world.cog, "betting", MagicMock(side_effect=RuntimeError("bug")))
    with caplog.at_level(logging.ERROR):
        response = await get(world)
    assert response.status == 500
    assert (await response.json()) == {"error": api.FAILED}
    hashed = links.token_hash(world.token)
    assert f"the bet page's state failed (link {links.short(hashed)})" in caplog.text
    assert world.token not in caplog.text


async def test_the_pages_own_path_shows_its_errors_in_the_page(world, monkeypatch):
    """A navigation to /<token> never shows raw JSON: a failure or the
    link's rate limit answers the shell showing the error."""
    monkeypatch.setattr(world.cog, "betting", MagicMock(side_effect=RuntimeError("bug")))
    failed = await world.client.get(f"/{world.token}")
    assert failed.status == 500 and failed.content_type == "text/html"
    assert embedded(await failed.text()) == {"error": api.FAILED}
    world.app[API].per_link = RateLimit(1, 0.01)
    await world.client.get(f"/{world.token}")
    limited = await world.client.get(f"/{world.token}")
    assert limited.status == 429 and limited.content_type == "text/html"
    assert embedded(await limited.text()) == {"error": api.SLOW_DOWN}
    assert int(limited.headers["Retry-After"]) >= 1
    assert "Content-Security-Policy" in limited.headers


async def test_without_the_parlays_cog_betting_is_off(world):
    world.bot.get_cog = lambda name: None
    response = await get(world)
    assert response.status == 503 and (await response.json()) == {"error": api.BETTING_OFF}
