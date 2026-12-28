from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from vezina.config import Config, OddsConfig, ParlaysConfig
from vezina.odds import cache
from vezina.odds.providers import NHL_FEED, NHLGame
from vezina.odds.service import PROPS_OFF, OddsService
from vezina.onboarding import store as profiles
from vezina.parlays import example, settlement
from vezina.parlays.draft import Draft
from vezina.parlays.example import AWAY, EXAMPLE_GAME_ID, EXAMPLE_GAMES, HOME, ExampleOdds
from vezina.parlays.offers import offers, prop_offers
from vezina.parlays.placing import ODDS_MOVED, Betting
from vezina.parlays.rules import (
    ANYTIME_GOAL,
    ASSISTS,
    BLOCKS,
    FIRST_GOAL,
    GOALS,
    LAST_GOAL,
    LOST,
    MONEYLINE,
    NO,
    OVER,
    POINTS,
    PP_POINTS,
    PUCKLINE,
    SAME_GAME_PARLAY,
    SAVES,
    SHOTS,
    TOTAL,
    UNDER,
    WON,
    YES,
    Leg,
    Selection,
)
from vezina.parlays.tree import locked
from vezina.services.cooldowns import Cooldown
from vezina.stocks import market
from vezina.stocks import store as stocks

NOW = datetime(2026, 12, 27, 17, 40, tzinfo=UTC)
GAME = 2026020500  # an NHL game's id


@dataclass
class CountingFeed:
    """The NHL feed, its calls counted (none is due: no NHL game is stored)."""

    name: str = NHL_FEED
    metered: bool = False
    cost: int = 0
    calls: list[Any] = field(default_factory=list)

    def available(self) -> str | None:
        return None

    async def fetch(self, games):
        self.calls.append(list(games))
        raise AssertionError("no call expected")

    async def close(self) -> None:
        pass


@pytest.fixture
async def odds_db():
    database = await cache.open_cache(":memory:")
    yield database
    await database.close()


def config(**odds: Any) -> Config:
    return Config(odds=OddsConfig(**odds), parlays=ParlaysConfig(bet_max_age_minutes=60))


def example_odds(db, odds_db, feed: CountingFeed | None = None, **odds: Any) -> ExampleOdds:
    return ExampleOdds(config(**odds), db, odds_db, {NHL_FEED: feed or CountingFeed()})


# ---- the game ---------------------------------------------------------------


FIRST = example.example_game(EXAMPLE_GAME_ID)


@pytest.mark.parametrize("minute", [0, 1, 30, 59])
def test_the_examples_start_staggered_2_to_5_hours_ahead_all_the_hour(minute):
    now = NOW.replace(minute=minute)
    starts = [example.start(game, now) for game in EXAMPLE_GAMES]
    assert timedelta(hours=2) < starts[0] - now <= timedelta(hours=3)
    assert starts == [datetime(2026, 12, 27, hour, tzinfo=UTC) for hour in (20, 21, 22)]


def test_the_example_games_are_distinct_and_no_nhl_games():
    ids = [game.game_id for game in EXAMPLE_GAMES]
    assert ids == [EXAMPLE_GAME_ID, 999_998, 999_997]
    assert all(example.is_example(i) and len(str(i)) < len(str(GAME)) for i in ids)
    assert not example.is_example(GAME)
    teams = [team for game in EXAMPLE_GAMES for team in (game.away, game.home)]
    assert teams == ["EXAMPLE", "DEBUG", "SAMPLE", "DEMO", "MOCK", "DRILL"]
    players = [player for game in EXAMPLE_GAMES for player in example.players(game)]
    assert len({p.nhl_id for p in players}) == len({p.name for p in players}) == 24
    for game in EXAMPLE_GAMES:  # four a team
        assert sorted(p.team for p in example.players(game)) == sorted([game.away, game.home] * 4)


async def test_the_example_is_on_offer_at_fixed_odds_without_calls_or_rows(db, odds_db):
    feed = CountingFeed()
    odds = example_odds(db, odds_db, feed)
    board = await odds.fresh_quotes(NOW)
    offered = offers(board.quotes)
    assert {o.game_id for o in offered} == {game.game_id for game in EXAMPLE_GAMES}
    found = {
        (o.selection.market, o.selection.side): o for o in offered if o.game_id == EXAMPLE_GAME_ID
    }
    assert {(m, s): (o.selection.point, o.odds_milli) for (m, s), o in found.items()} == {
        (MONEYLINE, AWAY): (None, 2300),
        (MONEYLINE, HOME): (None, 1667),
        (PUCKLINE, AWAY): (1.5, 1450),
        (PUCKLINE, HOME): (-1.5, 2750),
        (TOTAL, OVER): (6.5, 1950),
        (TOTAL, UNDER): (6.5, 1870),
    }
    first = found[(MONEYLINE, AWAY)]
    assert (first.game_id, first.away, first.home) == (EXAMPLE_GAME_ID, "EXAMPLE", "DEBUG")
    assert first.priced_at == NOW and first.start == example.start(FIRST, NOW)
    assert board.fetched_at == NOW
    assert feed.calls == []  # no NHL game: no odds call, for the example neither
    assert await cache.newest_fetch(odds_db, ok_only=False) is None  # nothing stored
    assert await odds.nhl_games(NOW) == []  # the refreshes never see it
    assert await odds.bet_games(NOW) == [example.nhl_game(game, NOW) for game in EXAMPLE_GAMES]
    assert (await odds.bet_games(NOW))[0] == NHLGame(
        EXAMPLE_GAME_ID, AWAY, HOME, example.start(FIRST, NOW)
    )


async def test_the_examples_prices_never_make_the_odds_fresh(db, odds_db):
    """vezina-8jl: with only the examples priced, the NHL's games are still
    refreshed on demand (their prices aren't the cache's)."""
    odds = example_odds(db, odds_db)
    assert await odds.quotes(NOW) and not await odds.is_fresh(NOW)


async def test_without_debug_there_is_no_example(db, odds_db):
    odds = OddsService(config(), db, odds_db, {NHL_FEED: CountingFeed()})
    assert (await odds.fresh_quotes(NOW)).quotes == ()
    assert await odds.bet_games(NOW) == []
    assert await odds.prop_quotes(NOW) == []
    assert odds.props_offered() is False  # no props source given


async def test_the_examples_props_follow_prop_markets(db, odds_db):
    odds = example_odds(db, odds_db)  # the default markets: no key needed for the example
    assert odds.props_offered() is True
    board = await odds.fresh_props(example.nhl_game(FIRST, NOW), NOW)
    found = prop_offers(board.quotes)
    assert board.problem is None and board.fetched_at == NOW
    assert {o.selection.market for o in found} == {ANYTIME_GOAL, POINTS, ASSISTS, SHOTS, SAVES}
    assert {o.game_id for o in found} == {EXAMPLE_GAME_ID}  # the game's only
    goalies = {p.nhl_id for p in example.players(FIRST) if p.position == "G"}
    assert {o.selection.player_id for o in found if o.selection.market == SAVES} == goalies
    assert all(o.selection.player_id not in goalies for o in found if o.selection.market != SAVES)
    every = prop_offers(await odds.prop_quotes(NOW))  # every game's, cached or not
    assert {o.game_id for o in every} == {game.game_id for game in EXAMPLE_GAMES}
    assert [o for o in every if o.game_id == EXAMPLE_GAME_ID] == found
    assert prop_offers(await odds.prop_quotes(NOW, 999_998)) == [
        o for o in every if o.game_id == 999_998
    ]
    assert await odds.prop_quotes(NOW, GAME) == []  # a real game's: the cache's only
    players = await odds.game_players(example.nhl_game(FIRST, NOW), NOW)
    assert players is not None and {p.team for p in players} == {AWAY, HOME}


async def test_no_prop_markets_no_example_props(db, odds_db):
    odds = example_odds(db, odds_db, prop_markets=())
    assert odds.props_offered() is False
    board = await odds.fresh_props(example.nhl_game(FIRST, NOW), NOW)
    assert (board.quotes, board.problem) == ((), PROPS_OFF)
    alternates = example_odds(db, odds_db, prop_markets=("player_goals", "player_goals_alternate"))
    assert example.prop_markets(alternates.config.prop_markets) == (GOALS,)


# ---- placing ----------------------------------------------------------------


@pytest.fixture
async def betting(db, odds_db):
    await profiles.assume_defaults(db, 1)
    await profiles.complete_onboarding(db, 1)
    nhl = SimpleNamespace(schedule=AsyncMock(return_value=[]))
    return Betting(
        db=db,
        odds=example_odds(db, odds_db),
        nhl=cast(Any, nhl),
        config=ParlaysConfig(),
        cooldown=Cooldown(timedelta(0)),
        journal=MagicMock(),
        clock=lambda: NOW,
    )


async def test_a_same_game_parlay_on_the_example_is_placed_end_to_end(betting, db):
    offered, _ = await betting.panel_offers(NOW)
    home_ml = next(o for o in offered if o.selection == Selection(MONEYLINE, HOME))
    props, teams, problem = await betting.game_props(EXAMPLE_GAME_ID, NOW)
    assert problem is None and teams[999_905] == HOME
    ashby = next(o for o in props if o.selection.player_id == 999_905 and o.selection.side == YES)
    picked = [home_ml, ashby]
    placement = await betting.place(
        1, Draft.of(picked, 10, False), locked(picked), poster=None, now=NOW
    )
    parlay = placement.parlay
    assert parlay is not None and parlay.kind == SAME_GAME_PARLAY
    assert [leg.leg.game_id for leg in parlay.legs] == [EXAMPLE_GAME_ID] * 2
    assert parlay.legs[0].leg.start == example.start(FIRST, NOW)
    assert parlay.legs[0].leg.provider == example.PROVIDER
    betting.nhl.schedule.assert_not_awaited()  # its schedule entry is its own
    assert (await stocks.account(db, 1)).cash == market.STARTING - 10


async def test_a_parlay_across_the_example_games_is_placed(betting):
    offered, _ = await betting.panel_offers(NOW)
    picked = [
        next(o for o in offered if o.game_id == game.game_id and o.selection.market == TOTAL)
        for game in EXAMPLE_GAMES
    ]
    placement = await betting.place(
        1, Draft.of(picked, 10, False), locked(picked), poster=None, now=NOW
    )
    parlay = placement.parlay
    assert parlay is not None and parlay.kind == "3-leg parlay"
    assert [leg.leg.game_id for leg in parlay.legs] == [g.game_id for g in EXAMPLE_GAMES]
    assert [leg.leg.start for leg in parlay.legs] == [example.start(g, NOW) for g in EXAMPLE_GAMES]
    betting.nhl.schedule.assert_not_awaited()


async def test_placing_on_the_example_reprices_and_refuses_as_usual(betting):
    offered, _ = await betting.panel_offers(NOW)
    away_ml = next(o for o in offered if o.selection == Selection(MONEYLINE, AWAY))
    moved = [(EXAMPLE_GAME_ID, away_ml.selection, 2000)]  # the member saw another price
    placement = await betting.place(1, Draft.of([away_ml], 10, False), moved, poster=None, now=NOW)
    assert placement.parlay is None and placement.text == ODDS_MOVED
    assert placement.repriced is not None and placement.repriced.legs[0].odds_milli == 2300
    broke = await betting.place(
        1, Draft.of([away_ml], 10_000, False), locked([away_ml]), poster=None, now=NOW
    )
    assert broke.parlay is None and "points in cash" in broke.text


# ---- settling -----------------------------------------------------------------


def example_leg(selection: Selection) -> Leg:
    return Leg(
        EXAMPLE_GAME_ID, AWAY, HOME, NOW, selection, 2000, "example", NOW, "example", FIRST.event_id
    )


def verdict(selection: Selection, hit: bool, away: int = 2, home: int = 3) -> str | None:
    result = example.final_result(FIRST, away, home)
    stats = example.prop_stats(selection, hit) if selection.is_prop else None
    found = settlement.leg_verdict(example_leg(selection), result, NOW, timedelta(hours=48), stats)
    return found[0] if found else None


def test_the_example_result_grades_its_game_bets():
    assert verdict(Selection(MONEYLINE, HOME), True) == WON
    assert verdict(Selection(MONEYLINE, AWAY), True) == LOST
    assert verdict(Selection(PUCKLINE, AWAY, 1.5), True) == WON
    assert verdict(Selection(TOTAL, UNDER, 6.5), True, 4, 3) == LOST


STAT_PICKS = [
    Selection(market, side, point, 999_901)
    for market, point in (
        (GOALS, 0.5),
        (ASSISTS, 0.5),
        (POINTS, 1.0),
        (SHOTS, 3.5),
        (BLOCKS, 1.5),
        (PP_POINTS, 0.5),
    )
    for side in (OVER, UNDER)
] + [Selection(SAVES, side, 26.5, 999_904) for side in (OVER, UNDER)]
SCORER_PICKS = [
    Selection(market, side, None, 999_901)
    for market in (ANYTIME_GOAL, FIRST_GOAL, LAST_GOAL)
    for side in (YES, NO)
]


@pytest.mark.parametrize("selection", STAT_PICKS + SCORER_PICKS, ids=str)
def test_prop_stats_make_a_player_bet_win_or_lose(selection):
    assert verdict(selection, True) == WON
    assert verdict(selection, False) == LOST
