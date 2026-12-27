"""The odds sources behind one interface (vezina-dp1.4).

A provider's `fetch(games)` makes one call and returns a `Fetched`: the
provider-neutral rows of vezina.odds.cache (events matched to NHL games,
their prices) and the call's usage (cost and the provider's own count of
credits used/remaining), or raises `FetchError` (the call failed; its usage,
when the provider reported any, still counts against the budget).

- NHL_FEED ("nhl", vezina.odds.nhl_feed): the NHL's own partner feed. Free,
  no key, unmetered (cost 0), gives NHL game ids.
- THE_ODDS_API ("the-odds-api", vezina.odds.the_odds_api): documented and
  metered (3 credits a call); events are matched to the NHL schedule by teams
  and start time.

Both validate every game's markets the same way (`market_ok`): both sides
priced, puck-line points opposite, both totals on one point, and implied
probabilities adding up to a bookmaker's plausible margin. A market that
fails is dropped (and logged), not the game.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx

from vezina.odds.cache import LINES, Event, Price, PropPrice, Usage
from vezina.parlays.rules import MARKETS, MILLI, MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER

log = logging.getLogger(__name__)

NHL_FEED = "nhl"
THE_ODDS_API = "the-odds-api"
# a market's implied probabilities (1 / decimal odds) add up to 1 plus the
# bookmaker's margin: outside this the prices are wrong or half-updated
MIN_OVERROUND = 1.0
MAX_OVERROUND = 1.25
MATCH_WINDOW = timedelta(hours=12)  # a provider's start vs the NHL's, to be the same game
TIMEOUT = 15.0


@dataclass(frozen=True)
class NHLGame:
    """A scheduled NHL game, to match a provider's events against."""

    game_id: int
    away: str
    home: str
    start: datetime


@dataclass(frozen=True)
class Fetched:
    """One successful call, parsed."""

    provider: str
    endpoint: str  # what was asked (no key)
    usage: Usage
    events: tuple[Event, ...] = ()
    prices: tuple[Price, ...] = ()
    markets: tuple[str, ...] = MARKETS
    kind: str = LINES  # vezina.odds.cache LINES, PROPS or EVENTS
    props: tuple[PropPrice, ...] = ()  # a PROPS call's
    event_id: str | None = None  # a PROPS call's event


class FetchError(Exception):
    """A failed call: `status` is recorded in the quota ledger, `usage` what
    the provider reported (it may still have cost credits). `halt`: don't
    call this provider again on its own (a bad key, the quota spent).
    `retry_after`: don't call it again for this long (rate-limited)."""

    def __init__(
        self,
        provider: str,
        endpoint: str,
        status: str,
        *,
        usage: Usage | None = None,
        halt: bool = False,
        retry_after: timedelta | None = None,
    ) -> None:
        super().__init__(f"{provider}: {status}")
        self.provider = provider
        self.endpoint = endpoint
        self.status = status
        self.usage = usage or Usage()
        self.halt = halt
        self.retry_after = retry_after


class Provider(Protocol):
    name: str
    metered: bool  # costs credits per call (budgeted), else free
    cost: int  # credits a call costs (0 when free)

    def available(self) -> str | None:
        """Why the provider can't be called (no key), or None."""
        ...

    async def fetch(self, games: Sequence[NHLGame]) -> Fetched: ...

    async def close(self) -> None: ...


@dataclass
class HttpProvider:
    """What both providers share: an httpx client (pass one in tests, with
    httpx.MockTransport) they close when they made it."""

    http: httpx.AsyncClient | None = None
    _own_http: bool = field(default=False, init=False)

    def client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True)
            self._own_http = True
        return self.http

    async def close(self) -> None:
        if self.http is not None and self._own_http:
            await self.http.aclose()
            self.http = None


def parse_time(value: Any) -> datetime | None:
    """A provider's ISO 8601 time ("Z" for UTC) in UTC; None when missing or malformed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


# ---- validation -------------------------------------------------------------


def _implied(prices: Iterable[Price]) -> float:
    return sum(MILLI / p.odds_milli for p in prices)


def market_problem(market: str, prices: Sequence[Price], away: str, home: str) -> str | None:
    """Why one game's prices for `market` (one bookmaker) aren't usable, or None."""
    sides = {p.outcome: p for p in prices}
    if len(sides) != len(prices):
        return "a side priced twice"
    wanted = {OVER, UNDER} if market == TOTAL else {away, home}
    if set(sides) != wanted:
        return f"sides {sorted(sides)}, wanted {sorted(wanted)}"
    if market == MONEYLINE and any(p.point is not None for p in prices):
        return "a moneyline with a line"
    if market == PUCKLINE:
        a, h = sides[away].point, sides[home].point
        if a is None or h is None or a != -h:
            return f"puck-line points {a} and {h} aren't opposite"
    if market == TOTAL:
        o, u = sides[OVER].point, sides[UNDER].point
        if o is None or o != u or o <= 0:
            return f"totals on {o} and {u}"
    overround = _implied(prices)
    if not MIN_OVERROUND <= overround <= MAX_OVERROUND:
        return f"implied probabilities add up to {overround:.3f}"
    return None


def usable_prices(event: Event, prices: Sequence[Price], provider: str) -> list[Price]:
    """The event's prices in the markets that pass `market_problem`; the
    others are logged and dropped."""
    kept: list[Price] = []
    for market in MARKETS:
        group = [p for p in prices if p.market == market]
        if not group:
            continue
        problem = market_problem(market, group, event.away, event.home)
        if problem is None:
            kept += group
        elif _first_time((provider, event.event_id, market, problem)):
            log.warning(
                "%s: skipping the %s of %s @ %s (%s): %s",
                provider,
                market,
                event.away,
                event.home,
                event.event_id,
                problem,
            )
    return kept


_logged: set[tuple[str, ...]] = set()  # problems already logged (each fetch repeats them)
LOGGED_MAX = 2000


def _first_time(problem: tuple[str, ...]) -> bool:
    """Whether `problem` is new (then remembered): log each one once."""
    if problem in _logged:
        return False
    if len(_logged) >= LOGGED_MAX:
        _logged.clear()
    _logged.add(problem)
    return True


# ---- matching ---------------------------------------------------------------


def match_game(away: str, home: str, start: datetime, games: Iterable[NHLGame]) -> NHLGame | None:
    """The NHL game between the two teams (either way round: a provider may
    list them swapped) starting within MATCH_WINDOW of `start`, the nearest."""
    pair = {away, home}
    near = [g for g in games if {g.away, g.home} == pair and abs(g.start - start) <= MATCH_WINDOW]
    return min(near, key=lambda g: abs(g.start - start)) if near else None
