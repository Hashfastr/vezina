from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from vezina.config import Config, OddsConfig, ParlaysConfig
from vezina.games import store as games
from vezina.nhl.models import ScheduledGame
from vezina.odds import cache
from vezina.odds.cache import Event, Price, Usage
from vezina.odds.providers import NHL_FEED, THE_ODDS_API, Fetched, FetchError, NHLGame
from vezina.odds.service import (
    NO_GAME_SOON,
    NO_PRICES,
    UNAVAILABLE,
    OddsService,
    best_quotes,
    make_providers,
    status_lines,
)
from vezina.parlays.rules import MONEYLINE, TOTAL

D = datetime(2026, 12, 27, 0, tzinfo=UTC)  # the first puck drop
GAME = 2026020500


def m(minutes: float) -> datetime:
    return D + timedelta(minutes=minutes)


@dataclass
class FakeProvider:
    """A provider whose calls are counted; `fail` / `empty` change its answer."""

    name: str
    metered: bool
    cost: int
    key: str = "k"
    fail: Exception | None = None
    empty: bool = False
    calls: list[list[NHLGame]] = field(default_factory=list)
    used: int = 0

    def available(self) -> str | None:
        return None if self.key else "no key"

    async def fetch(self, games):
        self.calls.append(list(games))
        if self.fail is not None:
            raise self.fail
        self.used += self.cost
        usage = Usage(self.cost, self.used if self.metered else None, None)
        if self.empty:
            return Fetched(self.name, "/odds", usage)
        event = Event(self.name, f"{self.name}-1", "BOS", "TOR", D, GAME)
        prices = (
            Price(event.event_id, MONEYLINE, "BOS", None, 2300, "book"),
            Price(event.event_id, MONEYLINE, "TOR", None, 1666, "book"),
        )
        return Fetched(self.name, "/odds", usage, (event,), prices)

    async def close(self) -> None:
        pass


@pytest.fixture
async def odds_db():
    database = await cache.open_cache(":memory:")
    yield database
    await database.close()


async def add_game(db, game_id=GAME, start=D):
    await games.upsert(db, ScheduledGame(game_id, "BOS", "TOR", start, "FUT"))


def service(db, odds_db, *providers, **odds):
    config = Config(odds=OddsConfig(**odds), parlays=ParlaysConfig(bet_max_age_minutes=60))
    return OddsService(config, db, odds_db, {p.name: p for p in providers})


def nhl(**kw) -> FakeProvider:
    return FakeProvider(NHL_FEED, metered=False, cost=0, **kw)


def paid(**kw) -> FakeProvider:
    return FakeProvider(THE_ODDS_API, metered=True, cost=3, **kw)


def test_make_providers_from_the_config():
    made = make_providers(OddsConfig(fallback="the-odds-api", api_key="k", nhl_country="CA"))
    assert set(made) == {NHL_FEED, THE_ODDS_API}
    assert made[NHL_FEED].available() is None
    assert made[THE_ODDS_API].available() is None
    assert set(make_providers(OddsConfig())) == {NHL_FEED}


async def test_no_games_no_calls(db, odds_db):
    feed = nhl()
    odds = service(db, odds_db, feed)
    assert await odds.scheduled_refresh(m(-300)) == "There are no upcoming games to price."
    assert feed.calls == []
    board = await odds.fresh_quotes(m(-300))
    assert (board.quotes, board.fetched_at, board.refreshed) == ((), None, False)
    assert feed.calls == []


async def test_free_feed_refreshes_through_the_game_day_gently(db, odds_db):
    await add_game(db)
    feed = nhl()
    odds = service(db, odds_db, feed)
    await odds.scheduled_refresh(m(-700))  # before the day's first target
    assert feed.calls == []
    assert await odds.scheduled_refresh(m(-600)) is None
    assert feed.calls[0] == [NHLGame(GAME, "BOS", "TOR", D)]
    await odds.scheduled_refresh(m(-590))  # min_refresh_minutes not passed
    assert len(feed.calls) == 1
    await odds.scheduled_refresh(m(-585))
    assert len(feed.calls) == 2
    await odds.scheduled_refresh(m(1))  # the last puck drop passed
    assert len(feed.calls) == 2
    quotes = await odds.quotes(m(-540))
    assert {q.price.outcome for q in quotes} == {"BOS", "TOR"}
    assert await odds.quotes(m(-10)) == []  # over bet_max_age_minutes old: not offered


async def test_metered_provider_only_at_targets_and_within_budget(db, odds_db):
    await add_game(db)
    api = paid()
    odds = service(db, odds_db, api, provider="the-odds-api", requests_per_month=106, reserve=100)
    for minute in (-700, -600, -590, -500, -120, -60):
        await odds.scheduled_refresh(m(minute))
    assert len(api.calls) == 2  # -600 and -120: 6 credits, then only the reserve is left
    assert await odds.scheduled_refresh(m(-30)) == "This month's odds budget is spent."
    assert len(api.calls) == 2
    # the prices from -120 are 90 minutes old: on demand may spend the reserve
    board = await odds.fresh_quotes(m(-30))
    assert board.refreshed and board.problem is None and len(api.calls) == 3


async def test_on_demand_refreshes_stale_odds_once_and_reports_why_not(db, odds_db):
    await add_game(db)
    api = paid()
    odds = service(db, odds_db, api, provider="the-odds-api", requests_per_month=500)
    board = await odds.fresh_quotes(m(-300))
    assert board.refreshed and board.problem is None and len(api.calls) == 1
    assert board.fetched_at == m(-300) and board.age(m(-290)) == timedelta(minutes=10)
    assert len(board.quotes) == 2
    again = await odds.fresh_quotes(m(-250))  # 50 minutes old: still fresh, no call
    assert not again.refreshed and again.problem is None and len(api.calls) == 1
    api.fail = FetchError(THE_ODDS_API, "/odds", "HTTP 500")
    stale = await odds.fresh_quotes(m(-200))  # 100 minutes old: refresh, which fails
    assert len(api.calls) == 2 and not stale.refreshed
    assert stale.problem == "The odds source has no prices right now; try again later."
    # the cache's prices are too old to bet on: none are offered
    assert stale.quotes == () and stale.fetched_at == m(-300)
    soon = await odds.fresh_quotes(m(-195))  # within min_refresh_minutes of that call
    assert len(api.calls) == 2 and soon.problem == "The odds were checked moments ago."
    ledger = await odds_db.fetchall("SELECT status FROM odds_fetches ORDER BY id")
    assert [r["status"] for r in ledger] == ["ok", "HTTP 500"]


async def test_no_key_means_no_calls(db, odds_db):
    await add_game(db)
    api = paid(key="")
    odds = service(db, odds_db, api, provider="the-odds-api")
    assert await odds.scheduled_refresh(m(-600)) == UNAVAILABLE
    board = await odds.fresh_quotes(m(-600))
    assert board.problem == UNAVAILABLE and api.calls == []
    status = await odds.status(m(-600))
    assert status.problem == "no key" and status.next_call is None


async def test_a_bad_key_halts_the_source(db, odds_db):
    await add_game(db)
    api = paid(fail=FetchError(THE_ODDS_API, "/odds", "HTTP 401: Invalid key", halt=True))
    odds = service(db, odds_db, api, provider="the-odds-api")
    await odds.scheduled_refresh(m(-600))
    await odds.scheduled_refresh(m(-120))
    assert len(api.calls) == 1  # not retried
    assert (await odds.status(m(-100))).problem == "stopped after HTTP 401: Invalid key"


async def test_a_spent_quota_halts_until_next_month(db, odds_db):
    await add_game(db)
    spent = FetchError(
        THE_ODDS_API, "/odds", "HTTP 429: quota", usage=Usage(None, 500, 0), halt=True
    )
    api = paid(fail=spent)
    odds = service(db, odds_db, api, provider="the-odds-api")
    await odds.scheduled_refresh(m(-600))
    assert odds.problem(api, m(-100)) == "stopped after HTTP 429: quota until 2027-01-01"
    assert odds.problem(api, datetime(2027, 1, 1, tzinfo=UTC)) is None


async def test_a_rate_limit_backs_off_then_the_next_scheduled_call_goes_ahead(db, odds_db):
    await add_game(db)
    limited = FetchError(
        THE_ODDS_API,
        "/odds",
        "HTTP 429: too many requests",
        usage=Usage(None, 30, 470),
        retry_after=timedelta(minutes=60),
    )
    api = paid(fail=limited)
    odds = service(db, odds_db, api, provider="the-odds-api")
    await odds.scheduled_refresh(m(-600))
    assert odds.problem(api, m(-590)) == (
        "stopped after HTTP 429: too many requests until 2026-12-26 15:00 UTC"
    )
    api.fail = None
    await odds.scheduled_refresh(m(-560))  # backing off, and no target is due anyway
    assert len(api.calls) == 1
    assert odds.problem(api, m(-540)) is None  # not until next month
    await odds.scheduled_refresh(m(-120))  # the next target
    assert len(api.calls) == 2 and await odds.is_fresh(m(-120))


async def test_a_day_of_several_waves_makes_only_the_configured_calls(db, odds_db):
    """Puck drops at D, D+30 min (one wave) and D+3 h (a second wave): calls at
    600, 120 and 30 minutes before the first and 30 before the second, however
    the loop's ticks fall; a started wave doesn't make the next game the day's
    first puck drop again."""
    for n, minutes in enumerate((0, 30, 180)):
        await add_game(db, GAME + n, m(minutes))
    api = paid()
    odds = service(db, odds_db, api, provider="the-odds-api")
    called: list[datetime] = []
    for tick in range(-700, 200, 5):
        before = len(api.calls)
        await odds.scheduled_refresh(m(tick))
        if len(api.calls) > before:
            called.append(m(tick))
    assert called == [m(-600), m(-120), m(-30), m(150)]
    assert await odds.next_call(m(160)) is None


async def test_an_unexpected_provider_error_is_counted_and_not_retried_at_once(db, odds_db):
    await add_game(db)
    api = paid(fail=TypeError("unhashable type: 'dict'"))
    odds = service(db, odds_db, api, provider="the-odds-api")
    assert await odds.scheduled_refresh(m(-600)) == NO_PRICES
    for minute in (-595, -590, -585):  # the loop's next ticks: no new call
        await odds.scheduled_refresh(m(minute))
    assert len(api.calls) == 1
    ledger = await odds_db.fetchall("SELECT cost, status FROM odds_fetches")
    assert [(r["cost"], r["status"]) for r in ledger] == [
        (3, "error: TypeError(\"unhashable type: 'dict'\")")
    ]


async def test_a_metered_source_refreshes_on_demand_only_within_a_day_of_a_game(db, odds_db):
    await add_game(db)
    api = paid()
    odds = service(db, odds_db, api, provider="the-odds-api")
    far = await odds.fresh_quotes(m(-25 * 60))
    assert far.problem == NO_GAME_SOON and api.calls == []
    near = await odds.fresh_quotes(m(-23 * 60))
    assert near.refreshed and len(api.calls) == 1
    feed = nhl()  # the free feed isn't limited
    free = service(db, await cache.open_cache(":memory:"), feed)
    assert (await free.fresh_quotes(m(-25 * 60))).refreshed and len(feed.calls) == 1


async def test_fallback_when_the_feed_fails_or_is_empty_at_targets_only(db, odds_db):
    await add_game(db)
    feed, api = nhl(empty=True), paid()
    odds = service(db, odds_db, feed, api, fallback="the-odds-api", api_key="k")
    assert await odds.scheduled_refresh(m(-600)) is None  # empty feed: the fallback priced it
    assert (len(feed.calls), len(api.calls)) == (1, 1)
    await odds.scheduled_refresh(m(-580))  # the feed again (every 15 min), the fallback waits
    assert (len(feed.calls), len(api.calls)) == (2, 1)
    feed.empty = False
    await odds.scheduled_refresh(m(-120))  # the feed works: no fallback call
    assert (len(feed.calls), len(api.calls)) == (3, 1)
    feed.fail = FetchError(NHL_FEED, "/feed", "HTTP 503")
    await odds.scheduled_refresh(m(-30))  # the feed fails at a target: the fallback
    assert (len(feed.calls), len(api.calls)) == (4, 2)
    # both sources priced the game: one source per market, the newest
    quotes = await odds.quotes(m(-20))
    assert {q.event.provider for q in quotes} == {THE_ODDS_API}


async def test_fallback_without_a_key_is_never_called(db, odds_db):
    await add_game(db)
    feed, api = nhl(empty=True), paid(key="")
    odds = service(db, odds_db, feed, api, fallback="the-odds-api")
    assert odds.fallback is None
    await odds.scheduled_refresh(m(-600))
    assert api.calls == []


def test_best_quotes_never_mixes_sources_in_a_market():
    def quote(provider, market, at):
        event = Event(provider, f"{provider}-e", "BOS", "TOR", D, GAME)
        return cache.Quote(event, Price(event.event_id, market, "TOR", None, 1900, "b"), at)

    old_ml, new_ml = quote(NHL_FEED, MONEYLINE, m(-60)), quote(THE_ODDS_API, MONEYLINE, m(-30))
    total = quote(NHL_FEED, TOTAL, m(-60))
    assert best_quotes([old_ml, new_ml, total], NHL_FEED) == [new_ml, total]
    tie = quote(THE_ODDS_API, MONEYLINE, m(-60))
    assert best_quotes([old_ml, tie], NHL_FEED) == [old_ml]  # the primary on a tie


def test_best_quotes_leave_out_stale_prices_and_a_duplicate_event():
    def quote(event_id, market, at, outcome="TOR"):
        event = Event(THE_ODDS_API, event_id, "BOS", "TOR", D, GAME)
        return cache.Quote(event, Price(event_id, market, outcome, None, 1900, "b"), at)

    old_total = quote("e1", TOTAL, m(-120))  # a market the newer fetches dropped
    old_event = quote("e1", MONEYLINE, m(-30))  # the game listed under a new event id since
    new_event = [quote("e2", MONEYLINE, m(-20)), quote("e2", MONEYLINE, m(-20), "BOS")]
    quotes = [old_total, old_event, *new_event]
    assert best_quotes(quotes, NHL_FEED, fresh_since=m(-60)) == new_event
    assert best_quotes(quotes, NHL_FEED) == [old_total, *new_event]


async def test_status_summary(db, odds_db):
    await add_game(db)
    feed, api = nhl(), paid()
    odds = service(db, odds_db, feed, api, fallback="the-odds-api", api_key="k")
    await odds.scheduled_refresh(m(-600))
    await cache.save_fetch(
        odds_db,
        THE_ODDS_API,
        at=m(-590),
        endpoint="/odds",
        markets=("moneyline",),
        usage=Usage(3, 42, 458),
    )
    status = await odds.status(m(-590))
    assert (status.provider, status.fallback, status.problem) == (NHL_FEED, THE_ODDS_API, None)
    assert (status.last_call, status.last_result, status.last_ok) == (m(-600), "ok", m(-590))
    assert status.next_call == m(-585)
    assert (status.metered, status.credits_used, status.credits_left) == (THE_ODDS_API, 42, 458)
    lines = status_lines(status, m(-590))
    assert lines[0] == "Odds source: nhl (fallback the-odds-api)"
    assert f"Next scheduled call: <t:{int(m(-585).timestamp())}:R>" in lines
    assert lines[-1] == (
        "the-odds-api credits this month: 42 used, 458 left of 500 "
        "(100 kept for on-demand refreshes)"
    )


async def test_prune_drops_started_events(db, odds_db):
    await add_game(db)
    odds = service(db, odds_db, nhl())
    await odds.scheduled_refresh(m(-600))
    assert await odds.prune(m(60)) == 0
    assert await odds.prune(m(60 * 25)) == 1
