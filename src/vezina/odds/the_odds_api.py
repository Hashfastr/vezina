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
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from vezina.nhl.teams import TEAMS
from vezina.odds.cache import Event, Price, Usage
from vezina.odds.providers import (
    MARKETS,
    THE_ODDS_API,
    Fetched,
    FetchError,
    HttpProvider,
    NHLGame,
    market_problem,
    match_game,
)
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER, decimal_to_milli

log = logging.getLogger(__name__)

URL = "https://api.the-odds-api.com/v4/sports/icehockey_nhl/odds"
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

    def endpoint(self) -> str:
        """The request as the ledger records it (no key)."""
        query = "&".join(f"{k}={v}" for k, v in self.params().items() if k != "apiKey")
        return f"{URL.removeprefix('https://api.the-odds-api.com')}?{query}"

    async def fetch(self, games: Sequence[NHLGame]) -> Fetched:
        endpoint = self.endpoint()
        try:
            resp = await self.client().get(URL, params=self.params())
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
            parsed = parse_odds(resp.json(), games, self.bookmakers)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:  # a shape not foreseen
            raise FetchError(self.name, endpoint, f"bad response: {exc!r}", usage=usage) from exc
        for label in parsed.unmatched:
            if label not in self._unmatched_logged:
                self._unmatched_logged.add(label)
                log.info("the-odds-api: no NHL game matches %s; skipped", label)
        if usage.cost is None:  # count what the call should have cost
            usage = Usage(self.cost, usage.used, usage.remaining)
        return Fetched(self.name, endpoint, usage, tuple(parsed.events), tuple(parsed.prices))


def _message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return data["message"][:200]
    return str(data)[:200]
