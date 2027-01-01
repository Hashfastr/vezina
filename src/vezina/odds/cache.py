"""The odds cache's file and store (see vezina.odds).

The provider client (vezina-dp1.4) parses a fetch into provider-neutral rows
(Event, Price, Usage) and saves it with `save_fetch`; parlays read the latest
prices of games not yet started with `upcoming_quotes`. Player props
(vezina-bra) are fetched one event at a time (PropPrice rows, a call of kind
PROPS) and read with `upcoming_props`. Every call is in the quota ledger with
its kind: LINES (the game markets), PROPS or EVENTS (an event list); the game
markets' freshness and pacing read LINES calls only, the credits spent count
every kind (one account).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from vezina.db import Database, Row

if TYPE_CHECKING:
    from vezina.config import Config  # config.py imports this module

log = logging.getLogger(__name__)

FILE_NAME = "odds.sqlite3"
MIGRATIONS = "vezina.odds.migrations"
OK = "ok"  # odds_fetches.status of a successful fetch
# odds_fetches.kind: what a call was for
LINES = "lines"  # the game markets (moneyline, puck line, total)
PROPS = "props"  # one event's player props
EVENTS = "events"  # the provider's list of events (their ids)
MONEYLINE = "moneyline"  # odds_prices.market (vezina.parlays.rules.MONEYLINE)


def cache_path(config: Config) -> str:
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
class PropPrice:
    """A player prop's price: `outcome` OVER/UNDER `point` of the player's
    stat, or YES/NO (point None) on him scoring (vezina.parlays.rules)."""

    event_id: str
    market: str  # vezina.parlays.rules PROP_MARKETS
    player_id: int  # NHL player id
    player: str  # the NHL's name for him
    outcome: str
    point: float | None
    odds_milli: int
    bookmaker: str
    last_update: datetime | None = None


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


@dataclass(frozen=True)
class PropQuote:
    """A cached player prop with its event, and when it was fetched."""

    event: Event
    prop: PropPrice
    fetched_at: datetime


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _event(r: Row) -> Event:
    """An odds_events row (or a row joined to its columns) as an Event."""
    return Event(
        r["provider"],
        r["event_id"],
        r["away"],
        r["home"],
        datetime.fromisoformat(r["commence_time"]),
        r["nhl_game_id"],
    )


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
    props: Sequence[PropPrice] = (),
    status: str = OK,
    kind: str = LINES,
    event_id: str | None = None,
    on_demand: bool = False,
) -> None:
    """Record one call (of `kind`, for `event_id` if one event's; made
    `on_demand`, on a member's request, or not) in the quota ledger, then its
    events and prices or props (one transaction). The ledger row is
    committed first, on its own: a call already paid for is counted even
    if its data can't be saved. Prices and props of an event not listed, or
    not over 1.00, are dropped. Each listed event's prices in `markets` (its
    props, for a PROPS call) are replaced by this fetch's (a line the bookmaker
    pulled disappears); an event's NHL game id, once matched, is kept when a
    later fetch doesn't match it."""
    fetched = _iso(at)
    await db.execute(
        "INSERT INTO odds_fetches (at, provider, endpoint, markets, cost, used, remaining, "
        "status, kind, event_id, on_demand) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            fetched,
            provider,
            endpoint,
            ",".join(markets),
            usage.cost,
            usage.used,
            usage.remaining,
            status,
            kind,
            event_id,
            on_demand,
        ),
    )
    listed = {event.event_id for event in events}
    kept = [p for p in prices if p.event_id in listed and p.odds_milli > 1000]
    kept_props = [p for p in props if p.event_id in listed and p.odds_milli > 1000]
    if len(kept) + len(kept_props) < len(prices) + len(props):
        log.warning(
            "%s: dropped %d prices of unlisted events or odds not over 1.00",
            provider,
            len(prices) + len(props) - len(kept) - len(kept_props),
        )
    if not events:
        return
    replaced = {LINES: "odds_prices", PROPS: "odds_props"}.get(kind)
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
            if replaced and markets:
                marks = ",".join("?" * len(markets))
                await db.execute(
                    f"DELETE FROM {replaced} WHERE provider = ? AND event_id = ? "
                    f"AND market IN ({marks})",
                    (provider, event.event_id, *markets),
                )
        await db.executemany(
            "INSERT OR REPLACE INTO odds_props (provider, event_id, market, player_id, player, "
            "outcome, point, odds_milli, bookmaker, last_update, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    provider,
                    p.event_id,
                    p.market,
                    p.player_id,
                    p.player,
                    p.outcome,
                    p.point,
                    p.odds_milli,
                    p.bookmaker,
                    _iso(p.last_update) if p.last_update else None,
                    fetched,
                )
                for p in kept_props
            ],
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
            _event(r),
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


async def moneylines(db: Database, nhl_game_id: int) -> dict[str, dict[str, int]]:
    """The last moneyline each bookmaker quoted for an NHL game, as
    "provider/bookmaker" -> team abbrev -> odds_milli. Prices stop refreshing
    at puck drop, so after the game this is the closing line (until `prune`).
    A price fetched after the start (an in-play line) is left out: it says
    nothing about who was the underdog."""
    rows = await db.fetchall(
        "SELECT p.provider, p.bookmaker, p.outcome, p.odds_milli "
        "FROM odds_events e JOIN odds_prices p "
        "ON p.provider = e.provider AND p.event_id = e.event_id "
        "WHERE e.nhl_game_id = ? AND p.market = ? AND p.fetched_at <= e.commence_time",
        (nhl_game_id, MONEYLINE),
    )
    books: dict[str, dict[str, int]] = {}
    for r in rows:
        book = books.setdefault(f"{r['provider']}/{r['bookmaker']}", {})
        book[r["outcome"]] = r["odds_milli"]
    return books


async def upcoming_props(
    db: Database, now: datetime, *, game_id: int | None = None
) -> list[PropQuote]:
    """The latest player props of every event matched to an NHL game (or to
    `game_id`) that starts after `now`, by start time, then market, player,
    outcome, point and bookmaker."""
    game = " AND e.nhl_game_id = ?" if game_id is not None else ""
    rows = await db.fetchall(
        "SELECT e.provider, e.event_id, e.away, e.home, e.commence_time, e.nhl_game_id, "
        "p.market, p.player_id, p.player, p.outcome, p.point, p.odds_milli, p.bookmaker, "
        "p.last_update, p.fetched_at FROM odds_events e JOIN odds_props p "
        "ON p.provider = e.provider AND p.event_id = e.event_id "
        f"WHERE e.commence_time > ? AND e.nhl_game_id IS NOT NULL{game} "
        "ORDER BY e.commence_time, e.event_id, p.market, p.player, p.outcome, p.point, "
        "p.bookmaker",
        (_iso(now), *(() if game_id is None else (game_id,))),
    )
    return [
        PropQuote(
            _event(r),
            PropPrice(
                r["event_id"],
                r["market"],
                r["player_id"],
                r["player"],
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


async def provider_event(
    db: Database, provider: str, game_id: int
) -> tuple[Event, datetime] | None:
    """The `provider`'s event matched to NHL game `game_id` (the one listed
    most recently) and when a fetch last listed it, or None."""
    row = await db.fetchone(
        "SELECT * FROM odds_events WHERE provider = ? AND nhl_game_id = ? "
        "ORDER BY fetched_at DESC LIMIT 1",
        (provider, game_id),
    )
    if row is None:
        return None
    return _event(row), datetime.fromisoformat(row["fetched_at"])


async def newest_fetch(
    db: Database,
    *,
    ok_only: bool = True,
    provider: str | None = None,
    kind: str = LINES,
    event_id: str | None = None,
) -> datetime | None:
    """When the newest successful call of `kind` ran (`ok_only=False`: any
    call, failed ones too), or None before the first; of one `provider` and
    `event_id` if given."""
    conditions, params = _where(
        provider, status=OK if ok_only else None, kind=kind, event_id=event_id
    )
    row = await db.fetchone(f"SELECT MAX(at) AS at FROM odds_fetches{conditions}", params)
    return _time(row["at"]) if row else None


def month_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _where(
    provider: str | None,
    *,
    status: str | None = None,
    since: datetime | None = None,
    kind: str | None = None,
    event_id: str | None = None,
    on_demand: bool | None = None,
) -> tuple[str, tuple[object, ...]]:
    """An odds_fetches WHERE clause (or "") and its parameters."""
    terms: list[str] = []
    params: list[object] = []
    for term, value in (
        ("provider = ?", provider),
        ("status = ?", status),
        ("kind = ?", kind),
        ("event_id = ?", event_id),
        ("on_demand = ?", on_demand),
    ):
        if value is not None:
            terms.append(term)
            params.append(value)
    if since is not None:
        terms.append("at >= ?")
        params.append(_iso(since))
    return (" WHERE " + " AND ".join(terms) if terms else ""), tuple(params)


async def used_this_month(db: Database, now: datetime, *, provider: str | None = None) -> int:
    """Quota spent since the start of `now`'s UTC month (of one `provider` if
    given), every kind of call: see `credits_used`."""
    return await credits_used(db, month_start(now), provider=provider)


async def credits_used(
    db: Database,
    since: datetime,
    *,
    provider: str | None = None,
    kind: str | None = None,
    event_id: str | None = None,
    on_demand: bool | None = None,
) -> int:
    """Quota spent since `since` (by one `provider`, on one `kind` of call, for
    one `event_id`, made on demand or not, if given): the sum of the calls'
    reported costs (a call that reported none counts 0)."""
    conditions, params = _where(
        provider, since=since, kind=kind, event_id=event_id, on_demand=on_demand
    )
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


async def latest_status(
    db: Database, provider: str, *, kind: str = LINES
) -> tuple[datetime, str] | None:
    """When the provider was last called for `kind` and how it went ("ok" or
    the problem)."""
    row = await db.fetchone(
        "SELECT at, status FROM odds_fetches WHERE provider = ? AND kind = ? "
        "ORDER BY at DESC, id DESC LIMIT 1",
        (provider, kind),
    )
    return (datetime.fromisoformat(row["at"]), row["status"]) if row else None


async def forget_event(db: Database, provider: str, event_id: str) -> None:
    """Drop an event the provider no longer has (with its prices and props),
    so its game's event is looked up again."""
    await db.execute(
        "DELETE FROM odds_events WHERE provider = ? AND event_id = ?", (provider, event_id)
    )


async def prune(db: Database, started_before: datetime) -> int:
    """Delete events that started before `started_before`, their prices and
    props with them (ON DELETE CASCADE); returns how many events went. The
    quota ledger is kept."""
    return await db.execute_count(
        "DELETE FROM odds_events WHERE commence_time < ?", (_iso(started_before),)
    )
