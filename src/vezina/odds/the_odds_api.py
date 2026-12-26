"""The Odds API (https://the-odds-api.com): documented, metered, keyed.

GET /v4/sports/icehockey_nhl/odds?apiKey=...&markets=h2h,spreads,totals
&oddsFormat=decimal&dateFormat=iso, with &bookmakers=<list> ([odds]
bookmakers; up to 10 count as one region) else &regions=us. A call costs
markets x regions = 3 credits; the x-requests-used / -remaining / -last
headers report the account's usage, which wins over our own count.

Response: [{id, commence_time, home_team, away_team (full names, e.g.
"Montréal Canadiens", "St Louis Blues"), bookmakers: [{key, title,
last_update, markets: [{key: h2h|spreads|totals, last_update, outcomes:
[{name: a team's full name | "Over" | "Under", price (decimal), point}]}]}]}].

Team names map to NHL abbrevs (accents and punctuation ignored, former names
kept as aliases); an event is matched to the NHL game between the same teams
starting within 12 hours of it, else skipped (logged once). Each market's
prices come from the first bookmaker of [odds] bookmakers that has it (with
no list, the first the API lists), if they pass validation.

Player props (vezina-bra) come one event at a time: GET
/v4/sports/icehockey_nhl/events/{id}/odds?markets=<[odds] prop_markets>,
costing the markets that have data x regions (an empty answer costs
nothing); the event ids from GET /v4/sports/icehockey_nhl/events, which is
free. Response: {id, commence_time, home_team, away_team, bookmakers: [{key,
markets: [{key, last_update, outcomes: [{name: "Over" | "Under" | "Yes" |
"No", description: the player's name, price, point}]}]}]}. Each player's
line (market, player, point) comes from the first bookmaker by priority that
prices it, main markets before their alternates (which only add lines); a
line priced on both sides must add up to a plausible margin (a line with a side
unusably priced is dropped), a one-sided one (an anytime goal's Yes) at most
MAX_PROP_ODDS. Players are matched to the game's NHL rosters
(vezina.odds.players): unmatched or ambiguous names, two of a bookmaker's names
in a market matching one player, and a saves line on a skater (or a skater's
on a goalie), are dropped.
"""

from __future__ import annotations

import logging
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from vezina.contracts.players import Player
from vezina.nhl.teams import TEAMS
from vezina.odds.cache import EVENTS, PROPS, Event, Price, PropPrice, Usage
from vezina.odds.players import is_goalie, match_player
from vezina.odds.providers import (
    MARKETS,
    MIN_OVERROUND,
    THE_ODDS_API,
    Fetched,
    FetchError,
    HttpProvider,
    NHLGame,
    market_problem,
    match_game,
)
from vezina.parlays.rules import (
    ANYTIME_GOAL,
    ASSISTS,
    BLOCKS,
    FIRST_GOAL,
    GOALS,
    LAST_GOAL,
    MILLI,
    MONEYLINE,
    NO,
    OVER,
    POINTS,
    PP_POINTS,
    PUCKLINE,
    SAVES,
    SHOTS,
    STAT_MARKETS,
    TOTAL,
    UNDER,
    YES,
    decimal_to_milli,
    prop_point_ok,
)

log = logging.getLogger(__name__)

HOST = "https://api.the-odds-api.com"
URL = f"{HOST}/v4/sports/icehockey_nhl/odds"
EVENTS_URL = f"{HOST}/v4/sports/icehockey_nhl/events"
EVENT_ODDS_URL = f"{HOST}/v4/sports/icehockey_nhl/events/{{event_id}}/odds"
# The Odds API's NHL player markets ([odds] prop_markets) -> the bets they price
PROP_API_MARKETS = {
    "player_goal_scorer_anytime": ANYTIME_GOAL,
    "player_goal_scorer_first": FIRST_GOAL,
    "player_goal_scorer_last": LAST_GOAL,
    "player_goals": GOALS,
    "player_assists": ASSISTS,
    "player_points": POINTS,
    "player_shots_on_goal": SHOTS,
    "player_blocked_shots": BLOCKS,
    "player_power_play_points": PP_POINTS,
    "player_total_saves": SAVES,
    "player_goals_alternate": GOALS,
    "player_assists_alternate": ASSISTS,
    "player_points_alternate": POINTS,
    "player_shots_on_goal_alternate": SHOTS,
    "player_blocked_shots_alternate": BLOCKS,
    "player_power_play_points_alternate": PP_POINTS,
    "player_total_saves_alternate": SAVES,
}
ALTERNATE = "_alternate"  # an alternate market's key ends so: more lines, never other prices
# a prop's longest price (odds_milli, +10000): a longer one is taken for a feed error
MAX_PROP_ODDS = 101 * MILLI
# a prop's two sides add up to 1 plus the bookmaker's margin, wider than a game
# line's (vezina.odds.providers MAX_OVERROUND)
MAX_PROP_OVERROUND = 1.35
# a 429 with credits left (calls too fast): no call for this long
RATE_LIMIT_BACKOFF = timedelta(minutes=60)
# our markets -> the API's
API_MARKETS = {MONEYLINE: "h2h", PUCKLINE: "spreads", TOTAL: "totals"}
OUR_MARKETS = {v: k for k, v in API_MARKETS.items()}
REGION = "us"
# names the API used or may use besides vezina.nhl.teams' (normalized)
ALIASES = {"utahhockeyclub": "UTA", "utahhc": "UTA"}


def _normal(name: str) -> str:
    """Lowercase letters and digits only, accents dropped: "Montréal" ->
    "montreal", "St. Louis" and "St Louis" -> "stlouis"."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return "".join(c for c in plain.lower() if c.isalnum())


BY_NAME = {_normal(t.name): t.abbrev for t in TEAMS} | ALIASES


def team_abbrev(name: Any) -> str | None:
    """An API team name as an NHL abbrev, or None."""
    return BY_NAME.get(_normal(name)) if isinstance(name, str) else None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _int_header(headers: httpx.Headers, name: str) -> int | None:
    try:
        return int(float(headers[name]))
    except (KeyError, ValueError):
        return None


def usage_of(headers: httpx.Headers) -> Usage:
    return Usage(
        cost=_int_header(headers, "x-requests-last"),
        used=_int_header(headers, "x-requests-used"),
        remaining=_int_header(headers, "x-requests-remaining"),
    )


def _outcomes(
    market: str, raw: Any, event: Event, book: str, at: datetime | None
) -> list[Price] | None:
    """A bookmaker's market as prices, or None when an outcome is unreadable."""
    prices: list[Price] = []
    for outcome in raw if isinstance(raw, list) else ():
        if not isinstance(outcome, dict):
            return None
        name = outcome.get("name")
        if market == TOTAL:
            side = {"over": OVER, "under": UNDER}.get(str(name).lower())
        else:
            side = team_abbrev(name)
        point = outcome.get("point")
        if market == MONEYLINE:
            point = None
        elif isinstance(point, bool) or not isinstance(point, int | float):
            return None
        try:
            odds = decimal_to_milli(outcome.get("price"))  # pyright: ignore[reportArgumentType]
        except (ArithmeticError, ValueError, TypeError):
            return None
        if side is None:
            return None
        prices.append(Price(event.event_id, market, side, point, odds, book, at))
    return prices or None


def _ordered_books(raw: Any, bookmakers: Sequence[str]) -> list[dict[str, Any]]:
    """The event's bookmakers we accept, by priority."""
    books = [b for b in raw if isinstance(b, dict)] if isinstance(raw, list) else []
    if not bookmakers:
        return books
    by_key = {b.get("key"): b for b in books}
    return [by_key[key] for key in bookmakers if key in by_key]


def event_prices(raw: Any, event: Event, bookmakers: Sequence[str]) -> list[Price]:
    """Per market, the first bookmaker's (by priority) usable prices."""
    prices: list[Price] = []
    books = _ordered_books(raw, bookmakers)
    for market in MARKETS:
        problems: list[str] = []
        for book in books:
            found = next(
                (
                    m
                    for m in book.get("markets") or ()
                    if isinstance(m, dict) and m.get("key") == API_MARKETS[market]
                ),
                None,
            )
            if found is None:
                continue
            key = str(book.get("key") or "")
            at = _time(found.get("last_update")) or _time(book.get("last_update"))
            group = _outcomes(market, found.get("outcomes"), event, key, at)
            problem = (
                "unreadable outcomes"
                if group is None
                else market_problem(market, group, event.away, event.home)
            )
            if group is not None and problem is None:
                prices += group
                break
            problems.append(f"{key}: {problem}")
        else:
            if problems:
                log.info(
                    "the-odds-api: no usable %s for %s @ %s: %s",
                    market,
                    event.away,
                    event.home,
                    "; ".join(problems),
                )
    return prices


@dataclass(frozen=True)
class Parsed:
    events: list[Event]
    prices: list[Price]
    unmatched: list[str]  # "Away @ Home <start>" of events matched to no NHL game


def parse_odds(data: Any, games: Iterable[NHLGame], bookmakers: Sequence[str]) -> Parsed:
    """The response's events matched to NHL games, and their prices."""
    if not isinstance(data, list):
        raise ValueError("not a JSON list")
    games = list(games)
    parsed = Parsed([], [], [])
    for raw in data:
        if not isinstance(raw, dict):
            continue
        away, home = team_abbrev(raw.get("away_team")), team_abbrev(raw.get("home_team"))
        start, event_id = _time(raw.get("commence_time")), raw.get("id")
        label = f"{raw.get('away_team')} @ {raw.get('home_team')} {raw.get('commence_time')}"
        if away is None or home is None or start is None or not isinstance(event_id, str):
            parsed.unmatched.append(label)
            continue
        game = match_game(away, home, start, games)
        if game is None:
            parsed.unmatched.append(label)
            continue
        # the NHL's away/home: a price's side is a team abbrev either way
        event = Event(THE_ODDS_API, event_id, game.away, game.home, start, game.game_id)
        parsed.events.append(event)
        parsed.prices.extend(event_prices(raw.get("bookmakers"), event, bookmakers))
    return parsed


# ---- player props -----------------------------------------------------------


@dataclass(frozen=True)
class ParsedProps:
    props: list[PropPrice]
    # players' names matched to no player of the game, to several, to one of
    # the wrong position (a skater's saves), or to the same one as another name
    unmatched: list[str]


def _by_player(raw: Any) -> dict[str, list[dict[str, Any]]]:
    """A market's outcomes grouped by player (their `description`)."""
    found: dict[str, list[dict[str, Any]]] = {}
    for outcome in raw if isinstance(raw, list) else ():
        name = outcome.get("description") if isinstance(outcome, dict) else None
        if isinstance(name, str) and name.strip():
            found.setdefault(name.strip(), []).append(outcome)
    return found


def _prop_line(market: str, outcome: dict[str, Any]) -> tuple[str, float | None] | None:
    """One outcome's (side, point), or None when unreadable or implausible."""
    stat = market in STAT_MARKETS
    sides = {"over": OVER, "under": UNDER} if stat else {"yes": YES, "no": NO}
    side = sides.get(str(outcome.get("name")).strip().lower())
    if side is None:
        return None
    if not stat:  # a YES/NO line has no point, whatever the outcome says
        return side, None
    raw = outcome.get("point")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    point = float(raw)
    return (side, point) if prop_point_ok(point) else None


def _prop_price(
    market: str,
    outcome: dict[str, Any],
    event_id: str,
    player: Player,
    book: str,
    at: datetime | None,
) -> PropPrice | None:
    """One outcome as a prop's price, or None when unreadable or implausible."""
    line = _prop_line(market, outcome)
    if line is None:
        return None
    side, point = line
    price = outcome.get("price")
    if isinstance(price, bool) or not isinstance(price, int | float):
        return None
    try:
        odds = decimal_to_milli(price)
    except (ArithmeticError, ValueError):
        return None
    if odds > MAX_PROP_ODDS:
        return None
    return PropPrice(event_id, market, player.nhl_id, player.name, side, point, odds, book, at)


def prop_lines(
    market: str,
    outcomes: Sequence[dict[str, Any]],
    event_id: str,
    player: Player,
    book: str,
    at: datetime | None,
) -> dict[float | None, list[PropPrice]]:
    """A bookmaker's usable lines of one player in one market, by point (None
    for YES/NO): a side priced twice, or at an unusable price, drops its line
    (its margin can't be checked); both sides priced must add up to
    MIN_OVERROUND..MAX_PROP_OVERROUND."""
    lines: dict[float | None, dict[str, PropPrice]] = {}
    dropped: set[float | None] = set()  # a side priced twice, or unusably
    for outcome in outcomes:
        price = _prop_price(market, outcome, event_id, player, book, at)
        if price is None:
            if (line := _prop_line(market, outcome)) is not None:
                dropped.add(line[1])
            continue
        sides = lines.setdefault(price.point, {})
        if price.outcome in sides:
            dropped.add(price.point)
        sides[price.outcome] = price
    usable: dict[float | None, list[PropPrice]] = {}
    for point, sides in lines.items():
        implied = sum(MILLI / p.odds_milli for p in sides.values())
        plausible = len(sides) == 1 or MIN_OVERROUND <= implied <= MAX_PROP_OVERROUND
        if point not in dropped and plausible:
            usable[point] = list(sides.values())
    return usable


def _market(book: dict[str, Any], key: str) -> dict[str, Any] | None:
    """The bookmaker's market `key`, if it has it."""
    for market in book.get("markets") or ():
        if isinstance(market, dict) and market.get("key") == key:
            return market
    return None


def parse_props(
    data: Any,
    event: Event,
    markets: Sequence[str],
    bookmakers: Sequence[str],
    players: Sequence[Player],
) -> ParsedProps:
    """An event-odds response's player props (see the module); raises
    ValueError when it isn't the event asked for."""
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    if data.get("id") != event.event_id:
        raise ValueError(f"the response is event {data.get('id')!r}, not {event.event_id}")
    books = _ordered_books(data.get("bookmakers"), bookmakers)
    parsed = ParsedProps([], [])
    taken: set[tuple[str, int, float | None]] = set()  # (market, player, point) priced
    named: dict[str, Player | None] = {}
    for key in sorted(markets, key=lambda k: k.endswith(ALTERNATE)):  # main markets first
        market = PROP_API_MARKETS.get(key)
        if market is None:
            continue
        for book in books:
            found = _market(book, key)
            if found is None:
                continue
            at = _time(found.get("last_update")) or _time(book.get("last_update"))
            by_player = _by_player(found.get("outcomes"))
            for name in by_player:
                if name not in named:
                    named[name] = match_player(name, players)
            # two of the book's names on one player (a namesake not on the
            # rosters): which lines are his is unknown, so neither name's are used
            names_of = Counter(p.nhl_id for n in by_player if (p := named[n]) is not None)
            for name, outcomes in by_player.items():
                player = named[name]
                if (
                    player is None
                    or is_goalie(player) != (market == SAVES)
                    or names_of[player.nhl_id] > 1
                ):
                    if name not in parsed.unmatched:
                        parsed.unmatched.append(name)
                    continue
                book_key = str(book.get("key") or "")
                lines = prop_lines(market, outcomes, event.event_id, player, book_key, at)
                for point, prices in lines.items():
                    if (market, player.nhl_id, point) not in taken:
                        taken.add((market, player.nhl_id, point))
                        parsed.props.extend(prices)
    return parsed


@dataclass
class TheOddsAPI(HttpProvider):
    api_key: str = field(default="", repr=False)
    bookmakers: tuple[str, ...] = ()
    name: str = THE_ODDS_API
    metered: bool = True
    cost: int = len(MARKETS)  # credits: markets x 1 region (or up to 10 bookmakers)
    _unmatched_logged: set[str] = field(default_factory=set, init=False, repr=False)

    def available(self) -> str | None:
        return None if self.api_key else "no ODDS_API_KEY (or [odds] api_key) is set"

    def params(self) -> dict[str, str]:
        params = {
            "apiKey": self.api_key,
            "markets": ",".join(API_MARKETS[m] for m in MARKETS),
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        if self.bookmakers:
            params["bookmakers"] = ",".join(self.bookmakers)
        else:
            params["regions"] = REGION
        return params

    def endpoint(self, url: str = URL, params: dict[str, str] | None = None) -> str:
        """A request as the ledger records it (no key)."""
        params = self.params() if params is None else params
        query = "&".join(f"{k}={v}" for k, v in params.items() if k != "apiKey")
        return f"{url.removeprefix(HOST)}?{query}"

    async def _get(self, url: str, params: dict[str, str], endpoint: str) -> tuple[Any, Usage]:
        """GET `url`: its JSON and the usage it reported; raises FetchError."""
        try:
            resp = await self.client().get(url, params=params)
        except httpx.HTTPError as exc:
            raise FetchError(self.name, endpoint, f"unreachable: {exc!r}") from exc
        usage = usage_of(resp.headers)
        if resp.status_code in (401, 429):
            # a bad key or the quota spent: stop, don't retry. A 429 with credits
            # left (or unknown) is calls too fast: back off for a while instead
            spent = resp.status_code == 401 or usage.remaining == 0
            raise FetchError(
                self.name,
                endpoint,
                f"HTTP {resp.status_code}: {_message(resp)}",
                usage=usage,
                halt=spent,
                retry_after=None if spent else RATE_LIMIT_BACKOFF,
            )
        if resp.status_code >= 400:
            raise FetchError(self.name, endpoint, f"HTTP {resp.status_code}", usage=usage)
        try:
            return resp.json(), usage
        except ValueError as exc:
            raise FetchError(self.name, endpoint, f"bad response: {exc!r}", usage=usage) from exc

    def _log_unmatched(self, labels: Iterable[str], what: str) -> None:
        for label in labels:
            if label not in self._unmatched_logged:
                self._unmatched_logged.add(label)
                log.info("the-odds-api: %s %s; skipped", what, label)

    async def fetch(self, games: Sequence[NHLGame]) -> Fetched:
        endpoint = self.endpoint()
        data, usage = await self._get(URL, self.params(), endpoint)
        try:
            parsed = parse_odds(data, games, self.bookmakers)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:  # a shape not foreseen
            raise FetchError(self.name, endpoint, f"bad response: {exc!r}", usage=usage) from exc
        self._log_unmatched(parsed.unmatched, "no NHL game matches")
        if usage.cost is None:  # count what the call should have cost
            usage = Usage(self.cost, usage.used, usage.remaining)
        return Fetched(self.name, endpoint, usage, tuple(parsed.events), tuple(parsed.prices))

    async def events(self, games: Sequence[NHLGame]) -> Fetched:
        """The API's NHL events matched to `games`, for their ids (a free call)."""
        params = {"apiKey": self.api_key, "dateFormat": "iso"}
        endpoint = self.endpoint(EVENTS_URL, params)
        data, usage = await self._get(EVENTS_URL, params, endpoint)
        try:
            parsed = parse_odds(data, games, ())  # an event list: no bookmakers, no prices
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise FetchError(self.name, endpoint, f"bad response: {exc!r}", usage=usage) from exc
        self._log_unmatched(parsed.unmatched, "no NHL game matches")
        usage = Usage(usage.cost or 0, usage.used, usage.remaining)
        return Fetched(self.name, endpoint, usage, tuple(parsed.events), markets=(), kind=EVENTS)

    def props_params(self, markets: Sequence[str]) -> dict[str, str]:
        return {**self.params(), "markets": ",".join(markets)}

    @staticmethod
    def props_cost(markets: Sequence[str]) -> int:
        """The most a props call costs: a credit per market (up to 10
        bookmakers, or the one region, count once)."""
        return len(set(markets))

    async def props(
        self, event: Event, markets: Sequence[str], players: Sequence[Player]
    ) -> Fetched:
        """One event's player props in `markets` (API keys, PROP_API_MARKETS),
        players matched among `players` (the game's rosters)."""
        url = EVENT_ODDS_URL.format(event_id=event.event_id)
        params = self.props_params(markets)
        endpoint = self.endpoint(url, params)
        data, usage = await self._get(url, params, endpoint)
        try:
            parsed = parse_props(data, event, markets, self.bookmakers, players)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise FetchError(self.name, endpoint, f"bad response: {exc!r}", usage=usage) from exc
        self._log_unmatched(
            (f"{name} ({event.away} @ {event.home})" for name in parsed.unmatched),
            "no player of the game (one, of that position) is",
        )
        if usage.cost is None:  # count the most it could have cost
            usage = Usage(self.props_cost(markets), usage.used, usage.remaining)
        start = _time(data.get("commence_time")) or event.commence_time
        listed = Event(
            event.provider, event.event_id, event.away, event.home, start, event.nhl_game_id
        )
        return Fetched(
            self.name,
            endpoint,
            usage,
            (listed,),
            markets=tuple(dict.fromkeys(PROP_API_MARKETS[m] for m in markets)),
            kind=PROPS,
            props=tuple(parsed.props),
            event_id=event.event_id,
        )


def _message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return data["message"][:200]
    return str(data)[:200]
