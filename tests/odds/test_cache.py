from datetime import UTC, datetime, timedelta

import pytest

from vezina.config import BotConfig, Config, OddsConfig
from vezina.db import Database
from vezina.odds import cache
from vezina.odds.cache import Event, Price, Usage
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER

NOW = datetime(2026, 12, 26, 15, tzinfo=UTC)
MARKETS = (MONEYLINE, PUCKLINE, TOTAL)


def event(event_id: str = "e1", hours: float = 4, game_id: int | None = 2026020500) -> Event:
    return Event("theoddsapi", event_id, "BOS", "TOR", NOW + timedelta(hours=hours), game_id)


def prices(event_id: str = "e1", ml: int = 1909) -> list[Price]:
    return [
        Price(event_id, MONEYLINE, "TOR", None, ml, "draftkings", NOW - timedelta(minutes=2)),
        Price(event_id, MONEYLINE, "BOS", None, 2000, "draftkings"),
        Price(event_id, PUCKLINE, "TOR", -1.5, 2500, "fanduel"),
        Price(event_id, TOTAL, OVER, 6.5, 1952, "draftkings"),
        Price(event_id, TOTAL, UNDER, 6.5, 1869, "draftkings"),
    ]


async def save(
    db,
    at: datetime = NOW,
    events=(),
    rows=(),
    cost: int | None = 3,
    status: str = cache.OK,
    markets=MARKETS,
):
    await cache.save_fetch(
        db,
        "theoddsapi",
        at=at,
        endpoint="/v4/sports/icehockey_nhl/odds",
        markets=markets,
        usage=Usage(cost=cost, used=100, remaining=400),
        events=events,
        prices=rows,
        status=status,
    )


def test_cache_path_beside_the_database_or_configured():
    assert cache.cache_path(Config(bot=BotConfig(db_path="/app/var/vezina.sqlite3"))) == (
        "/app/var/odds.sqlite3"
    )
    assert cache.cache_path(Config(bot=BotConfig(db_path="vezina.sqlite3"))) == "odds.sqlite3"
    assert cache.cache_path(Config(bot=BotConfig(db_path=":memory:"))) == ":memory:"
    configured = Config(odds=OddsConfig(cache_path="/tmp/o.sqlite3"))
    assert cache.cache_path(configured) == "/tmp/o.sqlite3"


async def test_opens_its_own_file_with_its_own_migrations(tmp_path):
    main = await Database.open(str(tmp_path / "vezina.sqlite3"))
    odds = await cache.open_cache(str(tmp_path / "odds.sqlite3"))
    try:
        tables = {r["name"] for r in await odds.fetchall("SELECT name FROM sqlite_master")}
        assert {"odds_events", "odds_prices", "odds_fetches", "odds_props"} <= tables
        assert "parlays" not in tables and "kv" not in tables  # no main migrations
        assert [
            r["version"] for r in await odds.fetchall("SELECT version FROM schema_version")
        ] == [1, 2, 3]
        main_tables = {r["name"] for r in await main.fetchall("SELECT name FROM sqlite_master")}
        assert "odds_events" not in main_tables and "parlays" in main_tables
        assert await odds.migrate() == 3  # idempotent
    finally:
        await odds.close()
        await main.close()


async def test_a_fetch_round_trips(odds_db):
    await save(odds_db, events=[event()], rows=prices())
    quotes = await cache.upcoming_quotes(odds_db, NOW)
    assert len(quotes) == 5
    first = quotes[0]
    assert first.event == event()
    assert first.price == prices()[1]  # moneyline BOS sorts before TOR
    assert first.fetched_at == NOW
    tor = next(q for q in quotes if q.price.market == MONEYLINE and q.price.outcome == "TOR")
    assert tor.price.last_update == NOW - timedelta(minutes=2)
    puck = next(q for q in quotes if q.price.market == PUCKLINE)
    assert (puck.price.point, puck.price.odds_milli, puck.price.bookmaker) == (
        -1.5,
        2500,
        "fanduel",
    )
    [fetch] = await odds_db.fetchall("SELECT * FROM odds_fetches")
    assert (fetch["markets"], fetch["cost"], fetch["used"], fetch["remaining"]) == (
        "moneyline,puckline,total",
        3,
        100,
        400,
    )


async def test_a_later_fetch_replaces_the_events_prices(odds_db):
    await save(odds_db, events=[event()], rows=prices())
    later = NOW + timedelta(hours=1)
    # the puck line was pulled; the moneyline moved; NHL id not matched this time
    rows = [p for p in prices(ml=1833) if p.market != PUCKLINE]
    await save(odds_db, at=later, events=[event(game_id=None)], rows=rows)
    quotes = await cache.upcoming_quotes(odds_db, NOW)
    assert {q.price.market for q in quotes} == {MONEYLINE, TOTAL}
    tor = next(q for q in quotes if q.price.outcome == "TOR")
    assert (tor.price.odds_milli, tor.fetched_at) == (1833, later)
    assert tor.event.nhl_game_id == 2026020500  # the earlier match is kept


async def test_a_fetch_of_some_markets_keeps_the_others(odds_db):
    await save(odds_db, events=[event()], rows=prices())
    later = NOW + timedelta(hours=1)
    totals = [p for p in prices() if p.market == TOTAL]
    await save(odds_db, at=later, events=[event()], rows=totals, markets=(TOTAL,))
    fetched = {q.price.market: q.fetched_at for q in await cache.upcoming_quotes(odds_db, NOW)}
    assert fetched == {MONEYLINE: NOW, PUCKLINE: NOW, TOTAL: later}


async def test_upcoming_leaves_out_started_and_unmatched_events(odds_db):
    events = [event("e1"), event("e2", hours=-1), event("e3", game_id=None)]
    rows = prices("e1") + prices("e2") + prices("e3")
    await save(odds_db, events=events, rows=rows)
    assert {q.event.event_id for q in await cache.upcoming_quotes(odds_db, NOW)} == {"e1"}
    later = NOW + timedelta(hours=5)  # e1 started too
    assert await cache.upcoming_quotes(odds_db, later) == []


async def test_newest_fetch(odds_db):
    assert await cache.newest_fetch(odds_db) is None
    await save(odds_db, events=[event()], rows=prices())
    failed = NOW + timedelta(minutes=30)
    await save(odds_db, at=failed, cost=None, status="HTTP 500")
    assert await cache.newest_fetch(odds_db) == NOW
    assert await cache.newest_fetch(odds_db, ok_only=False) == failed


async def test_quota_used_this_month(odds_db):
    await save(odds_db, at=datetime(2026, 11, 30, 23, 59, tzinfo=UTC), cost=3)
    await save(odds_db, at=datetime(2026, 12, 1, tzinfo=UTC), cost=3)
    await save(odds_db, at=datetime(2026, 12, 20, tzinfo=UTC), cost=2)
    await save(odds_db, at=datetime(2026, 12, 21, tzinfo=UTC), cost=None, status="timeout")
    assert await cache.used_this_month(odds_db, NOW) == 5
    assert await cache.used_this_month(odds_db, datetime(2027, 1, 1, tzinfo=UTC)) == 0
    assert await cache.latest_usage(odds_db) == Usage(None, 100, 400)


async def test_latest_usage_skips_calls_without_usage_headers(odds_db):
    await save(odds_db, at=NOW, cost=3)
    await cache.save_fetch(
        odds_db,
        "theoddsapi",
        at=NOW + timedelta(minutes=30),
        endpoint="/odds",
        markets=MARKETS,
        usage=Usage(),
        status="unreachable",
    )
    assert await cache.latest_usage(odds_db, provider="theoddsapi") == Usage(3, 100, 400)


async def test_latest_usage_before_any_call(odds_db):
    assert await cache.latest_usage(odds_db) is None
    assert await cache.used_this_month(odds_db, NOW) == 0


async def test_prune_drops_old_events_and_their_prices(odds_db):
    old = event("old", hours=-72)
    await save(odds_db, events=[old, event("e1")], rows=prices("old") + prices("e1"))
    assert await cache.prune(odds_db, NOW - timedelta(days=2)) == 1
    left = await odds_db.fetchall("SELECT DISTINCT event_id FROM odds_prices")
    assert [r["event_id"] for r in left] == ["e1"]
    assert len(await odds_db.fetchall("SELECT * FROM odds_fetches")) == 1  # ledger kept
    assert await cache.prune(odds_db, NOW - timedelta(days=2)) == 0


def test_cache_path_must_not_be_the_main_database(tmp_path):
    main = str(tmp_path / "vezina.sqlite3")
    same = Config(bot=BotConfig(db_path=main), odds=OddsConfig(cache_path=main))
    with pytest.raises(ValueError, match="can't be the main database"):
        cache.cache_path(same)
    # the default file beside a main database itself named odds.sqlite3
    named = Config(bot=BotConfig(db_path=str(tmp_path / cache.FILE_NAME)))
    with pytest.raises(ValueError, match="can't be the main database"):
        cache.cache_path(named)


async def test_unlisted_or_invalid_prices_are_dropped_and_the_call_still_counted(odds_db):
    stray = Price("not-listed", MONEYLINE, "TOR", None, 1909, "draftkings")
    bad = Price("e1", TOTAL, OVER, 5.5, 1000, "draftkings")  # 1.00: breaks the CHECK
    await save(odds_db, events=[event()], rows=[*prices(), stray, bad])
    assert len(await cache.upcoming_quotes(odds_db, NOW)) == 5
    assert await cache.used_this_month(odds_db, NOW) == 3


async def test_the_ledger_row_survives_a_failed_save_of_the_data(odds_db, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(odds_db, "executemany", broken)
    with pytest.raises(RuntimeError):
        await save(odds_db, events=[event()], rows=prices())
    assert await cache.used_this_month(odds_db, NOW) == 3  # the paid call is counted
    assert await odds_db.fetchall("SELECT * FROM odds_events") == []  # the data rolled back


async def test_ledger_queries_by_provider(odds_db):
    await save(odds_db, at=NOW - timedelta(hours=2), cost=3)
    await cache.save_fetch(
        odds_db,
        "nhl",
        at=NOW,
        endpoint="/v1/partner-game/US/now",
        markets=MARKETS,
        usage=Usage(cost=0),
        status="HTTP 500",
    )
    assert await cache.newest_fetch(odds_db, ok_only=False) == NOW
    assert await cache.newest_fetch(odds_db, provider="nhl") is None
    assert await cache.newest_fetch(odds_db, provider="theoddsapi") == NOW - timedelta(hours=2)
    assert await cache.used_this_month(odds_db, NOW, provider="theoddsapi") == 3
    assert await cache.used_this_month(odds_db, NOW, provider="nhl") == 0
    assert await cache.latest_usage(odds_db, provider="theoddsapi") == Usage(3, 100, 400)
    later = NOW + timedelta(days=10)  # next month: nothing reported yet
    assert await cache.latest_usage(odds_db, since=cache.month_start(later)) is None
    assert await cache.latest_status(odds_db, "nhl") == (NOW, "HTTP 500")
    assert await cache.latest_status(odds_db, "other") is None


# ---- player props (vezina-bra) ------------------------------------------------

MCDAVID, DRAISAITL = 8478402, 8477934


def props(event_id: str = "e1", over: int = 1950) -> list[cache.PropPrice]:
    mcdavid, draisaitl = (event_id, "points", MCDAVID, "Connor McDavid"), "Leon Draisaitl"
    return [
        cache.PropPrice(*mcdavid, OVER, 1.5, over, "dk"),
        cache.PropPrice(*mcdavid, UNDER, 1.5, 1870, "dk"),
        cache.PropPrice(event_id, "anytime_goal", DRAISAITL, draisaitl, "yes", None, 2300, "dk"),
    ]


async def save_props(db, rows, *, at=NOW, markets=("points", "anytime_goal"), cost=2, ev=None):
    await cache.save_fetch(
        db,
        "theoddsapi",
        at=at,
        endpoint="/v4/sports/icehockey_nhl/events/e1/odds",
        markets=markets,
        usage=Usage(cost, None, None),
        events=[ev or event()],
        props=rows,
        kind=cache.PROPS,
        event_id="e1",
    )


async def test_props_round_trip_and_replace_their_markets(odds_db):
    await save(odds_db, events=[event()], rows=prices())
    await save_props(odds_db, props())
    [first] = [q for q in await cache.upcoming_props(odds_db, NOW) if q.prop.point == 1.5][:1]
    assert first.event == event() and first.fetched_at == NOW
    assert first.prop == props()[0]
    # a later call of one market replaces only that market's props, not the prices
    later = NOW + timedelta(minutes=30)
    await save_props(odds_db, props(over=2000)[:2], at=later, markets=("points",))
    found = await cache.upcoming_props(odds_db, later)
    assert {(q.prop.market, q.prop.odds_milli, q.fetched_at) for q in found} == {
        ("points", 2000, later),
        ("points", 1870, later),
        ("anytime_goal", 2300, NOW),
    }
    assert len(await cache.upcoming_quotes(odds_db, later)) == 5
    # a props answer that drops a market's props removes them
    await save_props(odds_db, [], at=later, markets=("anytime_goal",))
    assert {q.prop.market for q in await cache.upcoming_props(odds_db, later)} == {"points"}


async def test_props_of_one_game_and_started_games(odds_db):
    await save_props(odds_db, props())
    assert len(await cache.upcoming_props(odds_db, NOW, game_id=2026020500)) == 3
    assert await cache.upcoming_props(odds_db, NOW, game_id=1) == []
    assert await cache.upcoming_props(odds_db, NOW + timedelta(hours=4)) == []  # started
    assert await cache.prune(odds_db, NOW + timedelta(hours=5)) == 1
    assert await odds_db.fetchone("SELECT 1 FROM odds_props") is None  # pruned with it


async def test_the_ledger_keeps_props_calls_apart_from_the_game_lines(odds_db):
    """A props call is no game-lines refresh (their freshness and pacing read
    LINES calls only) but its credits count for the month like any call."""
    await save(odds_db, at=NOW - timedelta(hours=2), events=[event()], rows=prices(), cost=3)
    await save_props(odds_db, props(), at=NOW, cost=2)
    assert await cache.newest_fetch(odds_db) == NOW - timedelta(hours=2)
    assert await cache.newest_fetch(odds_db, kind=cache.PROPS) == NOW
    assert await cache.newest_fetch(odds_db, kind=cache.PROPS, event_id="e2") is None
    assert await cache.latest_status(odds_db, "theoddsapi") == (NOW - timedelta(hours=2), "ok")
    assert await cache.used_this_month(odds_db, NOW) == 5
    since = NOW - timedelta(hours=1)
    assert await cache.credits_used(odds_db, since, kind=cache.PROPS) == 2
    assert await cache.credits_used(odds_db, since, kind=cache.LINES) == 0


async def test_an_events_call_lists_events_without_prices(odds_db):
    listed = event("e9", game_id=2026020501)
    await cache.save_fetch(
        odds_db,
        "theoddsapi",
        at=NOW,
        endpoint="/v4/sports/icehockey_nhl/events",
        markets=(),
        usage=Usage(0, 10, 490),
        events=[listed],
        kind=cache.EVENTS,
    )
    assert await cache.provider_event(odds_db, "theoddsapi", 2026020501) == (listed, NOW)
    assert await cache.provider_event(odds_db, "nhl", 2026020501) is None
    assert await cache.upcoming_quotes(odds_db, NOW) == []
    assert await cache.latest_usage(odds_db) == Usage(0, 10, 490)  # the account's count


async def test_a_prop_priced_twice_is_kept_once(odds_db):
    twice = props()[:1] * 2
    await save_props(odds_db, twice)
    assert len(await cache.upcoming_props(odds_db, NOW)) == 1


async def test_moneylines_are_the_pre_game_prices_per_bookmaker(odds_db):
    await save(odds_db, events=[event()], rows=prices())
    assert await cache.moneylines(odds_db, 2026020500) == {
        "theoddsapi/draftkings": {"TOR": 1909, "BOS": 2000}
    }
    assert await cache.moneylines(odds_db, 1) == {}
    # an in-play fetch after puck drop replaces them: no closing line left
    await save(odds_db, at=NOW + timedelta(hours=5), events=[event()], rows=prices(ml=1100))
    assert await cache.moneylines(odds_db, 2026020500) == {}
