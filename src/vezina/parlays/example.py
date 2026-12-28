"""The debug example game (vezina-vx5): with [bot] debug and [parlays]
enabled, /bet, the bet page, /odds and /props always have a game to bet on,
for testing, at no odds API call or credit.

It is EXAMPLE @ DEBUG (team abbrevs that aren't NHL teams', so every title
and pick says it is the example: "EXAMPLE @ DEBUG · Sat 9:00 PM ET",
"DEBUG -1.5"), game id EXAMPLE_GAME_ID (NHL game ids are ten digits, the
season's year first: a six-digit one never is one). It starts at the next
hour begun plus START_HOURS_AHEAD, so always 2 to 3 hours from now: it never
starts on its own. It has a moneyline, puck line and total, and the player
props of [odds] prop_markets (their bets) for four made-up players a team,
all at fixed plausible odds (EXAMPLE_PLAYERS, GAME_ODDS, STAT_LINES).

`ExampleOdds` is the OddsService cogs.parlays makes with [bot] debug: it
adds the example's prices, fetched "now" (always fresh), to what the cache
has, so they go through the normal offers, slip, re-pricing and placing
rules; the odds calls, schedule and budget only ever see the NHL's games.
Placing takes the example's schedule entry from `scheduled_game` (it isn't
on the NHL's schedule).

Its bets are never graded by the NHL settlement (cogs.parlays settle_game
skips EXAMPLE_GAME_ID, whatever the config: off, they wait for /bet-void),
only by /debug settle-example (cogs.debug): `final_result` is its official
result for the scores chosen, and `prop_stats` the player stats that make
one player bet win or lose; vezina.parlays.settlement grades the legs on
them as on any game's.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

from vezina.contracts.players import Player
from vezina.nhl.models import ScheduledGame
from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.odds.providers import NHLGame
from vezina.odds.service import PROPS_OFF, OddsService, PropBoard
from vezina.odds.the_odds_api import PROP_API_MARKETS
from vezina.parlays.rules import (
    ANYTIME_GOAL,
    ASSISTS,
    BLOCKS,
    FIRST_GOAL,
    GOALS,
    LAST_GOAL,
    MONEYLINE,
    OVER,
    POINTS,
    PP_POINTS,
    PUCKLINE,
    SAVES,
    SCORER_MARKETS,
    SHOTS,
    STAT_MARKETS,
    TOTAL,
    UNDER,
    YES,
    FinalScore,
    GameStats,
    PlayerLine,
    Selection,
)
from vezina.parlays.settlement import OFFICIAL, SCHEDULE_OK, GameResult

EXAMPLE_GAME_ID = 999_999
AWAY = "EXAMPLE"
HOME = "DEBUG"
PROVIDER = "example"  # the offers' provider, event id and bookmaker (shown on /odds)
EVENT_ID = "example"
BOOKMAKER = "example"
START_HOURS_AHEAD = 3
PRE_GAME = "FUT"  # its gameState on `scheduled_game`

# (market, side) -> (line, odds_milli)
GAME_ODDS: dict[tuple[str, str], tuple[float | None, int]] = {
    (MONEYLINE, AWAY): (None, 2300),
    (MONEYLINE, HOME): (None, 1667),
    (PUCKLINE, AWAY): (1.5, 1450),
    (PUCKLINE, HOME): (-1.5, 2750),
    (TOTAL, OVER): (6.5, 1950),
    (TOTAL, UNDER): (6.5, 1870),
}

STAR, FORWARD, DEFENSE, GOALIE = "star", "forward", "defense", "goalie"
# made-up players (ids no NHL player has: theirs are seven digits) and their tier
EXAMPLE_PLAYERS: tuple[tuple[Player, str], ...] = (
    (Player(999_901, "Mikko", "Lindqvist", AWAY, "C", 91), STAR),
    (Player(999_902, "Jordan", "Hale", AWAY, "L", 17), FORWARD),
    (Player(999_903, "Ryan", "Kowalczyk", AWAY, "D", 44), DEFENSE),
    (Player(999_904, "Tomas", "Varga", AWAY, "G", 31), GOALIE),
    (Player(999_905, "Connor", "Ashby", HOME, "C", 29), STAR),
    (Player(999_906, "Nikita", "Orlov", HOME, "R", 8), FORWARD),
    (Player(999_907, "Elias", "Brandt", HOME, "D", 5), DEFENSE),
    (Player(999_908, "Sam", "Pellerin", HOME, "G", 35), GOALIE),
)
# a tier's stat props: market -> (line, over odds_milli, under odds_milli)
STAT_LINES: dict[str, dict[str, tuple[float, int, int]]] = {
    STAR: {
        GOALS: (0.5, 2400, 1570),
        ASSISTS: (0.5, 1950, 1870),
        POINTS: (0.5, 1500, 2600),
        SHOTS: (3.5, 1950, 1870),
        BLOCKS: (0.5, 2100, 1720),
        PP_POINTS: (0.5, 2500, 1530),
    },
    FORWARD: {
        GOALS: (0.5, 3200, 1350),
        ASSISTS: (0.5, 2400, 1570),
        POINTS: (0.5, 1870, 1950),
        SHOTS: (2.5, 2000, 1800),
        BLOCKS: (0.5, 1800, 2000),
        PP_POINTS: (0.5, 3500, 1300),
    },
    DEFENSE: {
        GOALS: (0.5, 6500, 1110),
        ASSISTS: (0.5, 2600, 1500),
        POINTS: (0.5, 2200, 1670),
        SHOTS: (1.5, 1800, 2000),
        BLOCKS: (1.5, 1830, 1970),
        PP_POINTS: (0.5, 4000, 1250),
    },
    GOALIE: {SAVES: (26.5, 1870, 1950)},
}
# a skater tier's scorer props (YES only, as sportsbooks list them): market -> odds_milli
SCORER_ODDS: dict[str, dict[str, int]] = {
    STAR: {ANYTIME_GOAL: 2400, FIRST_GOAL: 8500, LAST_GOAL: 9000},
    FORWARD: {ANYTIME_GOAL: 3200, FIRST_GOAL: 12000, LAST_GOAL: 12500},
    DEFENSE: {ANYTIME_GOAL: 6500, FIRST_GOAL: 26000, LAST_GOAL: 26000},
}
# a stat market -> the PlayerLine field it reads (rules.STATS)
STAT_FIELDS = {
    GOALS: "goals",
    ASSISTS: "assists",
    POINTS: "points",
    SHOTS: "shots",
    BLOCKS: "blocks",
    PP_POINTS: "pp_points",
    SAVES: "saves",
}


def is_example(game_id: int) -> bool:
    return game_id == EXAMPLE_GAME_ID


def start(now: datetime) -> datetime:
    """Its start: the hour begun plus START_HOURS_AHEAD (2 to 3 hours from
    now), the same all the hour."""
    hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return hour + timedelta(hours=START_HOURS_AHEAD)


def event(now: datetime) -> Event:
    return Event(PROVIDER, EVENT_ID, AWAY, HOME, start(now), EXAMPLE_GAME_ID)


def nhl_game(now: datetime) -> NHLGame:
    return NHLGame(EXAMPLE_GAME_ID, AWAY, HOME, start(now))


def scheduled_game(starts: datetime) -> ScheduledGame:
    """Its schedule entry for placing: pre-game, starting at `starts` (its offer's start)."""
    return ScheduledGame(EXAMPLE_GAME_ID, AWAY, HOME, starts, PRE_GAME)


def players() -> list[Player]:
    return [player for player, _ in EXAMPLE_PLAYERS]


def prop_markets(api_markets: Iterable[str]) -> tuple[str, ...]:
    """The bets [odds] prop_markets price (vezina.odds.the_odds_api PROP_API_MARKETS)."""
    return tuple(dict.fromkeys(PROP_API_MARKETS[m] for m in api_markets))


def game_quotes(now: datetime) -> list[Quote]:
    """Its moneyline, puck line and total, fetched `now`."""
    ev = event(now)
    return [
        Quote(ev, Price(EVENT_ID, market, side, point, odds, BOOKMAKER), now)
        for (market, side), (point, odds) in GAME_ODDS.items()
    ]


def prop_quotes(now: datetime, markets: Sequence[str]) -> list[PropQuote]:
    """Its players' props in `markets` (bets, rules.PROP_MARKETS), fetched `now`."""
    ev = event(now)
    found: list[PropQuote] = []

    def add(market: str, player: Player, side: str, point: float | None, odds: int) -> None:
        prop = PropPrice(EVENT_ID, market, player.nhl_id, player.name, side, point, odds, BOOKMAKER)
        found.append(PropQuote(ev, prop, now))

    for player, tier in EXAMPLE_PLAYERS:
        for market in markets:
            if market in STAT_MARKETS and market in STAT_LINES[tier]:
                point, over, under = STAT_LINES[tier][market]
                add(market, player, OVER, point, over)
                add(market, player, UNDER, point, under)
            elif market in SCORER_MARKETS and tier in SCORER_ODDS:
                add(market, player, YES, None, SCORER_ODDS[tier][market])
    return found


def final_result(away_goals: int, home_goals: int) -> GameResult:
    """Its official final result with this score (no scoring summary: its
    props are graded on `prop_stats`)."""
    score = FinalScore(AWAY, HOME, away_goals, home_goals)
    return GameResult(EXAMPLE_GAME_ID, OFFICIAL, SCHEDULE_OK, score, ())


def prop_stats(selection: Selection, hit: bool) -> GameStats:
    """Player stats on which the player bet `selection` wins (`hit`) or loses:
    its player played (a goalie started) and his stat is the whole number
    just past its line, on the side wanted; a scorer bet's player scored the
    game's only goal or none."""
    if selection.player_id is None:
        raise ValueError(f"not a player prop: {selection}")
    player = selection.player_id
    if selection.market in STAT_MARKETS:
        point = selection.point or 0.0
        above, below = math.floor(point) + 1, max(0, math.ceil(point) - 1)
        value = above if hit == (selection.side == OVER) else below
        goalie = selection.market == SAVES
        line = PlayerLine(played=True, goalie=goalie, started=goalie)
        line = dataclasses.replace(line, **{STAT_FIELDS[selection.market]: value})
        return GameStats({player: line}, None, None)
    scored = hit == (selection.side == YES)
    goals = 1 if scored else 0
    scorer = player if scored else None
    return GameStats({player: PlayerLine(played=True, goals=goals, points=goals)}, scorer, scorer)


class ExampleOdds(OddsService):
    """The odds service with the example game on offer too (see the module):
    its prices are added to the cache's, never stored, fetched or counted."""

    def example_markets(self) -> tuple[str, ...]:
        return prop_markets(self.config.prop_markets)

    async def quotes(self, now: datetime) -> list[Quote]:
        return [*await super().quotes(now), *game_quotes(now)]

    def props_offered(self) -> bool:
        return bool(self.example_markets()) or super().props_offered()

    async def prop_quotes(self, now: datetime, game_id: int | None = None) -> list[PropQuote]:
        found: list[PropQuote] = []
        if game_id is None or not is_example(game_id):
            found = await super().prop_quotes(now, game_id)
        if game_id is None or is_example(game_id):
            found += prop_quotes(now, self.example_markets())
        return found

    async def fresh_props(self, game: NHLGame, now: datetime | None = None) -> PropBoard:
        if not is_example(game.game_id):
            return await super().fresh_props(game, now)
        now = now or datetime.now(UTC)
        quotes = tuple(prop_quotes(now, self.example_markets()))
        if not quotes:  # [odds] prop_markets is empty
            return PropBoard(game.game_id, (), None, PROPS_OFF)
        return PropBoard(game.game_id, quotes, now, None)

    async def bet_games(self, now: datetime) -> list[NHLGame]:
        return [*await super().bet_games(now), nhl_game(now)]

    async def game_players(self, game: NHLGame, now: datetime) -> list[Player] | None:
        if is_example(game.game_id):
            return players()
        return await super().game_players(game, now)
