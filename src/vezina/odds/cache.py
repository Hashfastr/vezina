"""The odds cache's file and store (see vezina.odds).

The provider client (vezina-dp1.4) parses a fetch into provider-neutral rows
(Event, Price, Usage) and saves it with `save_fetch`; parlays read the latest
prices of games not yet started with `upcoming_quotes`.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vezina.db import Database

log = logging.getLogger(__name__)

FILE_NAME = "odds.sqlite3"
MIGRATIONS = "vezina.odds.migrations"
OK = "ok"  # odds_fetches.status of a successful fetch


def cache_path(config: Any) -> str:
    """`[odds] cache_path`, else odds.sqlite3 beside the main database
    (`[bot] db_path`, which VEZINA_DB_PATH overrides); in memory when the main
    database is."""
    db_path = config.bot.db_path
    if config.odds.cache_path:
        path = config.odds.cache_path
    elif not db_path or db_path == ":memory:":
        return ":memory:"
    else:
        path = str(Path(db_path).parent / FILE_NAME)
    if path != ":memory:" and db_path and Path(path).resolve() == Path(db_path).resolve():
        # both would share one schema_version: the odds tables would never be created
        raise ValueError(
            f"[odds] cache_path: the odds cache can't be the main database ({db_path}); "
            "set another file"
        )
    return path


async def open_cache(path: str) -> Database:
    """Open (creating and migrating) the odds cache at `path`."""
    return await Database.open(path, MIGRATIONS)


@dataclass(frozen=True)
class Event:
    provider: str
    event_id: str
    away: str  # team abbrevs
    home: str
    commence_time: datetime
    nhl_game_id: int | None  # None until matched to the NHL schedule


@dataclass(frozen=True)
class Price:
    event_id: str
    market: str  # vezina.parlays.rules MARKETS
    outcome: str  # team abbrev, or OVER/UNDER
    point: float | None  # the line; None for a moneyline
    odds_milli: int
    bookmaker: str
    last_update: datetime | None = None  # the provider's timestamp, if any


@dataclass(frozen=True)
class Usage:
    """A call's quota, from the provider's usage headers (None: not sent)."""

    cost: int | None = None
    used: int | None = None
    remaining: int | None = None


@dataclass(frozen=True)
class Quote:
    """A cached price with its event, and when it was fetched."""

    event: Event
    price: Price
    fetched_at: datetime


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


async def save_fetch(
    db: Database,
    provider: str,
    *,
    at: datetime,
    endpoint: str,
    markets: Sequence[str],
    usage: Usage,
    events: Sequence[Event] = (),
    prices: Sequence[Price] = (),
    status: str = OK,
) -> None:
    """Record one call in the quota ledger, then its events and prices (one
    transaction). The ledger row is committed first, on its own: a call already
    paid for is counted even if its data can't be saved. Prices of an event not
    listed, or not over 1.00, are dropped. Each listed event's prices in
    `markets` are replaced by this fetch's (a line the bookmaker pulled
    disappears); an event's NHL game id, once matched, is kept when a later
    fetch doesn't match it."""
    fetched = _iso(at)
    await db.execute(
        "INSERT INTO odds_fetches (at, provider, endpoint, markets, cost, used, remaining, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            fetched,
            provider,
            endpoint,
            ",".join(markets),
            usage.cost,
            usage.used,
            usage.remaining,
            status,
        ),
    )
    listed = {event.event_id for event in events}
    kept = [p for p in prices if p.event_id in listed and p.odds_milli > 1000]
    if len(kept) < len(prices):
        log.warning(
            "%s: dropped %d prices of unlisted events or odds not over 1.00",
            provider,
            len(prices) - len(kept),
        )
    if not events:
        return
    async with db.transaction():
        for event in events:
            await db.execute(
                "INSERT INTO odds_events "
                "(provider, event_id, away, home, commence_time, nhl_game_id, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (provider, event_id) DO UPDATE SET away = excluded.away, "
                "home = excluded.home, commence_time = excluded.commence_time, "
                "nhl_game_id = COALESCE(excluded.nhl_game_id, nhl_game_id), "
                "fetched_at = excluded.fetched_at",
                (
                    provider,
                    event.event_id,
                    event.away,
                    event.home,
                    _iso(event.commence_time),
                    event.nhl_game_id,
                    fetched,
                ),
            )
            marks = ",".join("?" * len(markets))
            await db.execute(
                f"DELETE FROM odds_prices WHERE provider = ? AND event_id = ? "
                f"AND market IN ({marks})",
                (provider, event.event_id, *markets),
            )
        await db.executemany(
            "INSERT OR REPLACE INTO odds_prices (provider, event_id, market, outcome, point, "
            "odds_milli, bookmaker, last_update, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    provider,
                    p.event_id,
                    p.market,
                    p.outcome,
                    p.point,
                    p.odds_milli,
                    p.bookmaker,
                    _iso(p.last_update) if p.last_update else None,
                    fetched,
                )
                for p in kept
            ],
        )


async def upcoming_quotes(db: Database, now: datetime) -> list[Quote]:
    """The latest price of every event matched to an NHL game that starts
    after `now`, by start time, then market, outcome and bookmaker."""
    rows = await db.fetchall(
        "SELECT e.provider, e.event_id, e.away, e.home, e.commence_time, e.nhl_game_id, "
        "p.market, p.outcome, p.point, p.odds_milli, p.bookmaker, p.last_update, p.fetched_at "
        "FROM odds_events e JOIN odds_prices p "
        "ON p.provider = e.provider AND p.event_id = e.event_id "
        "WHERE e.commence_time > ? AND e.nhl_game_id IS NOT NULL "
        "ORDER BY e.commence_time, e.event_id, p.market, p.outcome, p.bookmaker",
        (_iso(now),),
    )
    return [
        Quote(
            Event(
                r["provider"],
                r["event_id"],
                r["away"],
                r["home"],
                datetime.fromisoformat(r["commence_time"]),
                r["nhl_game_id"],
            ),
            Price(
                r["event_id"],
                r["market"],
                r["outcome"],
                r["point"],
                r["odds_milli"],
                r["bookmaker"],
                _time(r["last_update"]),
            ),
            datetime.fromisoformat(r["fetched_at"]),
        )
        for r in rows
    ]


async def newest_fetch(
    db: Database, *, ok_only: bool = True, provider: str | None = None
) -> datetime | None:
    """When the newest successful fetch ran (`ok_only=False`: any call,
    failed ones too), or None before the first; of one `provider` if given."""
    conditions, params = _where(provider, status=OK if ok_only else None)
    row = await db.fetchone(f"SELECT MAX(at) AS at FROM odds_fetches{conditions}", params)
    return _time(row["at"]) if row else None


def month_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _where(
    provider: str | None, *, status: str | None = None, since: datetime | None = None
) -> tuple[str, tuple[object, ...]]:
    """An odds_fetches WHERE clause (or "") and its parameters."""
    terms: list[str] = []
    params: list[object] = []
    for term, value in (("provider = ?", provider), ("status = ?", status)):
        if value is not None:
            terms.append(term)
            params.append(value)
    if since is not None:
        terms.append("at >= ?")
        params.append(_iso(since))
    return (" WHERE " + " AND ".join(terms) if terms else ""), tuple(params)


async def used_this_month(db: Database, now: datetime, *, provider: str | None = None) -> int:
    """Quota spent since the start of `now`'s UTC month (of one `provider` if
    given): the sum of the calls' reported costs (a call that reported none
    counts 0)."""
    conditions, params = _where(provider, since=month_start(now))
    row = await db.fetchone(
        f"SELECT COALESCE(SUM(cost), 0) AS used FROM odds_fetches{conditions}", params
    )
    return row["used"] if row else 0


async def latest_usage(
    db: Database, *, provider: str | None = None, since: datetime | None = None
) -> Usage | None:
    """The usage the provider last reported (its own count of requests used
    and remaining): of the newest call that sent its usage headers (a timeout
    or a 5xx may not), or None before any did; only calls of `provider` and at
    or after `since`, when given."""
    conditions, params = _where(provider, since=since)
    headers = "(used IS NOT NULL OR remaining IS NOT NULL)"
    conditions += f" AND {headers}" if conditions else f" WHERE {headers}"
    row = await db.fetchone(
        f"SELECT cost, used, remaining FROM odds_fetches{conditions} "
        "ORDER BY at DESC, id DESC LIMIT 1",
        params,
    )
    return Usage(row["cost"], row["used"], row["remaining"]) if row else None


async def latest_status(db: Database, provider: str) -> tuple[datetime, str] | None:
    """When the provider was last called and how it went ("ok" or the problem)."""
    row = await db.fetchone(
        "SELECT at, status FROM odds_fetches WHERE provider = ? ORDER BY at DESC, id DESC LIMIT 1",
        (provider,),
    )
    return (datetime.fromisoformat(row["at"]), row["status"]) if row else None


async def prune(db: Database, started_before: datetime) -> int:
    """Delete events that started before `started_before`, their prices with
    them (ON DELETE CASCADE); returns how many events went. The quota ledger
    is kept."""
    return await db.execute_count(
        "DELETE FROM odds_events WHERE commence_time < ?", (_iso(started_before),)
    )
