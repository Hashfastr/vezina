"""The debug example games (vezina-vx5, vezina-8jl): with [bot] debug and
[parlays] enabled, /bet, the bet page, /odds and /props always have three
games to bet on (parlays across games too), for testing, at no odds API call
or credit.

They are EXAMPLE @ DEBUG, SAMPLE @ DEMO and MOCK @ DRILL (EXAMPLE_GAMES: team
abbrevs that aren't NHL teams', so every title and pick says it is an
example: "EXAMPLE @ DEBUG · Sat 9:00 PM ET", "DEBUG -1.5"), game ids 999_999,
999_998 and 999_997 (NHL game ids are ten digits, the season's year first: a
six-digit one never is one). Each starts at the next hour begun plus its
`hours_ahead` (3, 4 and 5: always 2 to 3, 3 to 4 and 4 to 5 hours from now),
so none ever starts on its own. Each has a moneyline, puck line and total
(its `odds`), and the player props of [odds] prop_markets (their bets) for
four made-up players a team, all at fixed plausible odds (`players`,
STAT_LINES, SCORER_ODDS by the player's tier).

`ExampleOdds` is the OddsService cogs.parlays makes with [bot] debug: it
adds the examples' prices, fetched "now" (always fresh), to what the cache
has, so they go through the normal offers, slip, re-pricing and placing
rules; the odds calls, schedule, budget and freshness (OddsService.is_fresh)
only ever see the NHL's games. Placing takes an example's schedule entry
from `scheduled_game` (they aren't on the NHL's schedule).

Their bets are never graded by the NHL settlement (cogs.parlays settle_game
skips them, whatever the config: off, they wait for /bet-void), only by
/debug settle-example (cogs.debug): `final_result` is a game's official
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

PROVIDER = "example"  # the offers' provider and bookmaker (shown on /odds)
BOOKMAKER = "example"
PRE_GAME = "FUT"  # its gameState on `scheduled_game`
STAR, FORWARD, DEFENSE, GOALIE = "star", "forward", "defense", "goalie"
# (market, side) -> (line, odds_milli)
GameOdds = dict[tuple[str, str], tuple[float | None, int]]


@dataclasses.dataclass(frozen=True)
class ExampleGame:
    """One example game: its id, teams, start (the hour begun plus
    `hours_ahead`), game odds and made-up players (ids no NHL player has:
    theirs are seven digits) with their tier."""

    game_id: int
    away: str
    home: str
    hours_ahead: int
    odds: GameOdds
    players: tuple[tuple[Player, str], ...]

    @property
    def event_id(self) -> str:
        return f"example-{self.game_id}"

    @property
    def title(self) -> str:
        return f"{self.away} @ {self.home}"


def game_odds(away: str, home: str, lines: tuple[int, int, int, int, int, int]) -> GameOdds:
    """A game's odds from `lines` (odds_milli): the away and home moneyline,
    away +1.5 and home -1.5, over and under 6.5."""
    away_ml, home_ml, away_pl, home_pl, over, under = lines
    return {
        (MONEYLINE, away): (None, away_ml),
        (MONEYLINE, home): (None, home_ml),
        (PUCKLINE, away): (1.5, away_pl),
        (PUCKLINE, home): (-1.5, home_pl),
        (TOTAL, OVER): (6.5, over),
        (TOTAL, UNDER): (6.5, under),
    }


EXAMPLE_GAME_ID = 999_999  # the first example game's (/debug settle-example's describes it)
AWAY = "EXAMPLE"
HOME = "DEBUG"
EXAMPLE_GAMES: tuple[ExampleGame, ...] = (
    ExampleGame(
        EXAMPLE_GAME_ID,
        AWAY,
        HOME,
        3,
        game_odds(AWAY, HOME, (2300, 1667, 1450, 2750, 1950, 1870)),
        (
            (Player(999_901, "Mikko", "Lindqvist", AWAY, "C", 91), STAR),
            (Player(999_902, "Jordan", "Hale", AWAY, "L", 17), FORWARD),
            (Player(999_903, "Ryan", "Kowalczyk", AWAY, "D", 44), DEFENSE),
            (Player(999_904, "Tomas", "Varga", AWAY, "G", 31), GOALIE),
            (Player(999_905, "Connor", "Ashby", HOME, "C", 29), STAR),
            (Player(999_906, "Nikita", "Orlov", HOME, "R", 8), FORWARD),
            (Player(999_907, "Elias", "Brandt", HOME, "D", 5), DEFENSE),
            (Player(999_908, "Sam", "Pellerin", HOME, "G", 35), GOALIE),
        ),
    ),
    ExampleGame(
        999_998,
        "SAMPLE",
        "DEMO",
        4,
        game_odds("SAMPLE", "DEMO", (1950, 1870, 1270, 4100, 2050, 1800)),
        (
            (Player(999_911, "Lukas", "Marek", "SAMPLE", "C", 88), STAR),
            (Player(999_912, "Owen", "Fairbanks", "SAMPLE", "R", 21), FORWARD),
            (Player(999_913, "Henrik", "Dahl", "SAMPLE", "D", 77), DEFENSE),
            (Player(999_914, "Jakub", "Novotny", "SAMPLE", "G", 30), GOALIE),
            (Player(999_915, "Tyler", "Rourke", "DEMO", "C", 19), STAR),
            (Player(999_916, "Anton", "Sjoberg", "DEMO", "L", 63), FORWARD),
            (Player(999_917, "Marcus", "Leclair", "DEMO", "D", 2), DEFENSE),
            (Player(999_918, "Felix", "Hartmann", "DEMO", "G", 40), GOALIE),
        ),
    ),
    ExampleGame(
        999_997,
        "MOCK",
        "DRILL",
        5,
        game_odds("MOCK", "DRILL", (1530, 2600, 1850, 2000, 1870, 1950)),
        (
            (Player(999_921, "Viktor", "Halvorsen", "MOCK", "C", 97), STAR),
            (Player(999_922, "Liam", "Castellano", "MOCK", "L", 12), FORWARD),
            (Player(999_923, "Oskar", "Lindgren", "MOCK", "D", 55), DEFENSE),
            (Player(999_924, "Matej", "Kral", "MOCK", "G", 1), GOALIE),
            (Player(999_925, "Dylan", "Mercer", "DRILL", "C", 14), STAR),
            (Player(999_926, "Pavel", "Zimin", "DRILL", "R", 71), FORWARD),
            (Player(999_927, "Grant", "Whitfield", "DRILL", "D", 6), DEFENSE),
            (Player(999_928, "Emil", "Rasmussen", "DRILL", "G", 33), GOALIE),
        ),
    ),
)
BY_ID = {game.game_id: game for game in EXAMPLE_GAMES}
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
    return game_id in BY_ID


def example_game(game_id: int) -> ExampleGame:
    """The example game of `game_id` (KeyError: not one)."""
    return BY_ID[game_id]


def start(game: ExampleGame, now: datetime) -> datetime:
    """The game's start: the hour begun plus its `hours_ahead`, the same all
    the hour (the first's: 2 to 3 hours from now)."""
    hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return hour + timedelta(hours=game.hours_ahead)


def event(game: ExampleGame, now: datetime) -> Event:
    return Event(PROVIDER, game.event_id, game.away, game.home, start(game, now), game.game_id)


def nhl_game(game: ExampleGame, now: datetime) -> NHLGame:
    return NHLGame(game.game_id, game.away, game.home, start(game, now))


def scheduled_game(game_id: int, starts: datetime) -> ScheduledGame:
    """An example game's schedule entry for placing: pre-game, starting at
    `starts` (its offer's start)."""
    game = example_game(game_id)
    return ScheduledGame(game_id, game.away, game.home, starts, PRE_GAME)


def players(game: ExampleGame) -> list[Player]:
    return [player for player, _ in game.players]


def prop_markets(api_markets: Iterable[str]) -> tuple[str, ...]:
    """The bets [odds] prop_markets price (vezina.odds.the_odds_api PROP_API_MARKETS)."""
    return tuple(dict.fromkeys(PROP_API_MARKETS[m] for m in api_markets))


def game_quotes(now: datetime) -> list[Quote]:
    """Every example game's moneyline, puck line and total, fetched `now`."""
    found: list[Quote] = []
    for game in EXAMPLE_GAMES:
        ev = event(game, now)
        found += [
            Quote(ev, Price(ev.event_id, market, side, point, odds, BOOKMAKER), now)
            for (market, side), (point, odds) in game.odds.items()
        ]
    return found


def prop_quotes(game: ExampleGame, now: datetime, markets: Sequence[str]) -> list[PropQuote]:
    """The game's players' props in `markets` (bets, rules.PROP_MARKETS), fetched `now`."""
    ev = event(game, now)
    found: list[PropQuote] = []

    def add(market: str, player: Player, side: str, point: float | None, odds: int) -> None:
        prop = PropPrice(
            ev.event_id, market, player.nhl_id, player.name, side, point, odds, BOOKMAKER
        )
        found.append(PropQuote(ev, prop, now))

    for player, tier in game.players:
        for market in markets:
            if market in STAT_MARKETS and market in STAT_LINES[tier]:
                point, over, under = STAT_LINES[tier][market]
                add(market, player, OVER, point, over)
                add(market, player, UNDER, point, under)
            elif market in SCORER_MARKETS and tier in SCORER_ODDS:
                add(market, player, YES, None, SCORER_ODDS[tier][market])
    return found


def final_result(game: ExampleGame, away_goals: int, home_goals: int) -> GameResult:
    """The game's official final result with this score (no scoring summary:
    its props are graded on `prop_stats`)."""
    score = FinalScore(game.away, game.home, away_goals, home_goals)
    return GameResult(game.game_id, OFFICIAL, SCHEDULE_OK, score, ())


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
    """The odds service with the example games on offer too (see the module):
    their prices are added to the cache's, never stored, fetched or counted."""

    def example_markets(self) -> tuple[str, ...]:
        return prop_markets(self.config.prop_markets)

    async def quotes(self, now: datetime) -> list[Quote]:
        return [*await super().quotes(now), *game_quotes(now)]

    def props_offered(self) -> bool:
        return bool(self.example_markets()) or super().props_offered()

    async def prop_quotes(self, now: datetime, game_id: int | None = None) -> list[PropQuote]:
        if game_id is not None and is_example(game_id):
            return prop_quotes(example_game(game_id), now, self.example_markets())
        found = await super().prop_quotes(now, game_id)
        if game_id is None:
            for game in EXAMPLE_GAMES:
                found += prop_quotes(game, now, self.example_markets())
        return found

    async def fresh_props(self, game: NHLGame, now: datetime | None = None) -> PropBoard:
        if not is_example(game.game_id):
            return await super().fresh_props(game, now)
        now = now or datetime.now(UTC)
        quotes = tuple(prop_quotes(example_game(game.game_id), now, self.example_markets()))
        if not quotes:  # [odds] prop_markets is empty
            return PropBoard(game.game_id, (), None, PROPS_OFF)
        return PropBoard(game.game_id, quotes, now, None)

    async def bet_games(self, now: datetime) -> list[NHLGame]:
        return [*await super().bet_games(now), *(nhl_game(g, now) for g in EXAMPLE_GAMES)]

    async def game_players(self, game: NHLGame, now: datetime) -> list[Player] | None:
        if is_example(game.game_id):
            return players(example_game(game.game_id))
        return await super().game_players(game, now)
