"""The NHL's own betting-partner feed: free, no key, NHL game ids included.

GET https://api-web.nhle.com/v1/partner-game/{country}/now (US = DraftKings,
CA = FanDuel). Undocumented, so parsed defensively: anything unexpected
drops that entry, market or game (logged), never the whole fetch. Schema as
a community client reads it (github.com/renenunezg/momentumnhl):

    {"currentOddsDate": "2026-12-26", "lastUpdatedUTC": "...",  # only with games
     "bettingPartner": {"name": "DraftKings", "country": "USA", ...},
     "games": [{"gameId": 2026020500, "gameType": 2, "startTimeUTC": "...Z",
                "homeTeam": {"abbrev": "TOR", "odds": [{"description":
                    "MONEY_LINE_2_WAY", "value": "-150", "qualifier": ""}, ...]},
                "awayTeam": {...}}]}

Odds entries per team: MONEY_LINE_2_WAY (overtime and shootout included),
PUCK_LINE (qualifier: the team's line, "-1.5"), OVER_UNDER (qualifier "O6.5"
or "U6.5", possibly under both teams); MONEY_LINE_3_WAY (regulation only)
isn't offered. Values are American odds, a number or a string ("+130",
"EVEN" = +100).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from vezina.odds.cache import Event, Price, Usage
from vezina.odds.providers import (
    NHL_FEED,
    Fetched,
    FetchError,
    HttpProvider,
    NHLGame,
    usable_prices,
)
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER, american_to_milli

log = logging.getLogger(__name__)

URL = "https://api-web.nhle.com/v1/partner-game/{country}/now"
# the feed is said to refuse non-browser clients (httpx's own User-Agent)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
MONEY_LINE = "MONEY_LINE_2_WAY"
PUCK_LINE = "PUCK_LINE"
OVER_UNDER = "OVER_UNDER"


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def american(value: Any) -> int | None:
    """An odds value as whole American odds (|odds| >= 100), else None:
    -150, "-150", "+130", "EVEN" (= +100), 130.0."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().upper()
        if text == "EVEN":
            return 100
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, int | float) or not math.isfinite(value) or value != int(value):
        return None  # inf / NaN ("Infinity" parses) is one bad entry, not a bad feed
    odds = int(value)
    return odds if abs(odds) >= 100 else None


def _point(text: Any) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _bookmaker(data: dict[str, Any]) -> str:
    partner = data.get("bettingPartner")
    name = partner.get("name") if isinstance(partner, dict) else None
    return "".join(name.split()).lower() if isinstance(name, str) and name.strip() else "nhl"


def _team_prices(
    event_id: str, abbrev: str, odds: Any, book: str, at: datetime | None
) -> list[Price]:
    """One team's entries as prices; an unreadable entry is skipped."""
    prices: list[Price] = []
    for entry in odds if isinstance(odds, list) else ():
        if not isinstance(entry, dict):
            continue
        kind, qualifier = entry.get("description"), entry.get("qualifier") or ""
        value = american(entry.get("value"))
        if value is None or not isinstance(qualifier, str):
            continue
        if kind == MONEY_LINE and not qualifier:
            market, side, point = MONEYLINE, abbrev, None
        elif kind == PUCK_LINE and (point := _point(qualifier)) is not None:
            market, side = PUCKLINE, abbrev
        elif kind == OVER_UNDER and qualifier[:1].upper() in ("O", "U"):
            market, side = TOTAL, OVER if qualifier[0].upper() == "O" else UNDER
            if (point := _point(qualifier[1:])) is None:
                continue
        else:
            continue
        prices.append(Price(event_id, market, side, point, american_to_milli(value), book, at))
    return prices


def _dedupe(prices: list[Price]) -> list[Price]:
    """Totals may be listed under both teams: the same price once. Different
    prices for one side stay (market_problem then drops the market)."""
    seen: dict[tuple[str, str, float | None, int], Price] = {}
    for p in prices:
        seen.setdefault((p.market, p.outcome, p.point, p.odds_milli), p)
    return list(seen.values())


@dataclass(frozen=True)
class ParsedGame:
    event: Event
    prices: tuple[Price, ...]


def parse_game(game: Any, book: str, at: datetime | None) -> ParsedGame | None:
    """One game of the feed, or None if it lacks its id, teams or start."""
    if not isinstance(game, dict):
        return None
    game_id, start = game.get("gameId"), _time(game.get("startTimeUTC"))
    away, home = game.get("awayTeam"), game.get("homeTeam")
    if not isinstance(game_id, int) or isinstance(game_id, bool) or start is None:
        return None
    if not isinstance(away, dict) or not isinstance(home, dict):
        return None
    away_abbrev, home_abbrev = away.get("abbrev"), home.get("abbrev")
    if not isinstance(away_abbrev, str) or not isinstance(home_abbrev, str):
        return None
    event = Event(NHL_FEED, str(game_id), away_abbrev, home_abbrev, start, game_id)
    prices = _dedupe(
        _team_prices(event.event_id, away_abbrev, away.get("odds"), book, at)
        + _team_prices(event.event_id, home_abbrev, home.get("odds"), book, at)
    )
    return ParsedGame(event, tuple(usable_prices(event, prices, NHL_FEED)))


def parse_feed(data: Any) -> tuple[list[Event], list[Price]]:
    """The feed's games (events, by NHL game id) and their usable prices."""
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    games = data.get("games")
    if games is None:
        games = []
    if not isinstance(games, list):
        raise ValueError("games is not a list")
    book, at = _bookmaker(data), _time(data.get("lastUpdatedUTC"))
    events: list[Event] = []
    prices: list[Price] = []
    for raw in games:
        parsed = parse_game(raw, book, at)
        if parsed is None:
            log.warning("nhl odds feed: skipping a malformed game: %.200r", raw)
            continue
        events.append(parsed.event)
        prices += parsed.prices
    return events, prices


@dataclass
class NHLPartnerFeed(HttpProvider):
    country: str = "US"
    name: str = NHL_FEED
    metered: bool = False
    cost: int = 0

    def available(self) -> str | None:
        return None

    async def fetch(self, games: Sequence[NHLGame]) -> Fetched:
        """One call; `games` is unused (the feed gives NHL game ids)."""
        url = URL.format(country=self.country)
        endpoint = url.removeprefix("https://api-web.nhle.com")
        try:
            resp = await self.client().get(url, headers={"User-Agent": USER_AGENT})
            resp.raise_for_status()
            events, prices = parse_feed(resp.json())
        except httpx.HTTPStatusError as exc:
            raise FetchError(self.name, endpoint, f"HTTP {exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise FetchError(self.name, endpoint, f"unreachable: {exc!r}") from exc
        except ValueError as exc:  # bad JSON or an unexpected shape
            raise FetchError(self.name, endpoint, f"bad response: {exc}") from exc
        return Fetched(self.name, endpoint, Usage(cost=0), tuple(events), tuple(prices))
