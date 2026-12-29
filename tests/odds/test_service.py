from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from vezina.config import Config, OddsConfig, ParlaysConfig
from vezina.games import store as games
from vezina.nhl.models import ScheduledGame
from vezina.odds import cache
from vezina.odds.cache import Event, Price, Usage
from vezina.odds.providers import NHL_FEED, THE_ODDS_API, Fetched, FetchError, NHLGame
from vezina.odds.service import (
    MONTH_SPENT,
    NO_GAME_SOON,
    NO_PRICES,
    ON_DEMAND_SPENT,
    PROPS_DAY_SPENT,
    PROPS_NONE,
    PROPS_NOT_LISTED,
    PROPS_OFF,
    PROPS_ROSTERS,
    PROPS_STARTED,
    PROPS_UNAVAILABLE,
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
    unusable: bool = False  # props that cost credits, but none survived parsing
    calls: list[list[NHLGame]] = field(default_factory=list)
    used: int = 0
    game_id: int = GAME  # the game it prices, starting at `start`
    start: datetime = D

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
        event = Event(self.name, f"{self.name}-1", "BOS", "TOR", self.start, self.game_id)
        prices = (
            Price(event.event_id, MONEYLINE, "BOS", None, 2300, "book"),
            Price(event.event_id, MONEYLINE, "TOR", None, 1666, "book"),
        )
        return Fetched(self.name, "/odds", usage, (event,), prices)

    async def close(self) -> None:
        pass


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
    assert (board.quotes, board.fetched_at) == ((), None)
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
    assert board.problem is None and len(api.calls) == 3


async def test_on_demand_refreshes_stale_odds_once_and_reports_why_not(db, odds_db):
    await add_game(db)
    api = paid()
    odds = service(db, odds_db, api, provider="the-odds-api", requests_per_month=500)
    board = await odds.fresh_quotes(m(-300))
    assert board.problem is None and len(api.calls) == 1
    assert board.fetched_at == m(-300) and board.age(m(-290)) == timedelta(minutes=10)
    assert len(board.quotes) == 2
    again = await odds.fresh_quotes(m(-250))  # 50 minutes old: still fresh, no call
    assert again.problem is None and len(api.calls) == 1
    api.fail = FetchError(THE_ODDS_API, "/odds", "HTTP 500")
    stale = await odds.fresh_quotes(m(-200))  # 100 minutes old: refresh, which fails
    assert len(api.calls) == 2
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
    assert near.problem is None and len(api.calls) == 1
    feed = nhl()  # the free feed isn't limited
    free = service(db, await cache.open_cache(":memory:"), feed)
    assert (await free.fresh_quotes(m(-25 * 60))).problem is None and len(feed.calls) == 1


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


YESTERDAY = GAME - 7  # a game of the day before, started 20 hours before GAME


def mornings_feed() -> FakeProvider:
    """The NHL feed in the morning (vezina-8jl): it still lists the day
    before's games, all started."""
    return nhl(game_id=YESTERDAY, start=m(-20 * 60))


async def test_a_call_pricing_only_started_games_leaves_the_odds_stale(db, odds_db):
    await add_game(db, YESTERDAY, m(-20 * 60))
    await add_game(db)
    feed, api = mornings_feed(), paid()
    odds = service(db, odds_db, feed, api, fallback="the-odds-api", api_key="k")
    await odds.scheduled_refresh(m(-600))  # the feed prices no game to come: the fallback
    assert (len(feed.calls), len(api.calls)) == (1, 1)
    await odds.scheduled_refresh(m(-305))  # the feed again; the fallback isn't due
    assert (len(feed.calls), len(api.calls)) == (2, 1)
    assert not await odds.is_fresh(m(-300))  # the feed's call priced only a started game
    # on demand: the fallback, though the feed was called moments ago
    board = await odds.fresh_quotes(m(-300))
    assert board.problem is None
    assert (len(feed.calls), len(api.calls)) == (2, 2)
    assert {q.event.nhl_game_id for q in board.quotes} == {GAME}


async def test_on_demand_metered_calls_spend_at_most_the_days_credits(db, odds_db):
    """A morning of members asking every 10 minutes while the feed still
    lists the day before's games: the fallback is asked on demand only within
    [odds] on_demand_credits_per_day (6: two calls of 3) over 24 hours
    (vezina-gcm.4, V-06: about 13 calls before); its scheduled calls don't
    count and aren't limited."""
    await add_game(db, YESTERDAY, m(-20 * 60))
    await add_game(db)
    feed, api = mornings_feed(), paid()
    odds = service(db, odds_db, feed, api, fallback="the-odds-api", api_key="k")
    boards = [await odds.fresh_quotes(m(minutes)) for minutes in range(-14 * 60, -11 * 60, 10)]
    assert len(api.calls) == 2 and boards[0].problem is None
    assert boards[-1].problem == NO_PRICES  # the feed's reason, as for a spent month
    assert await cache.credits_used(odds_db, m(-24 * 60), on_demand=True) == 6
    await odds.scheduled_refresh(m(-600))  # on schedule: not this budget's
    assert len(api.calls) == 3
    assert await cache.credits_used(odds_db, m(-24 * 60), on_demand=True) == 6
    # 24 hours after the first on-demand call, one more fits
    await add_game(db, GAME + 1, m(24 * 60))
    await odds.fresh_quotes(m(10 * 60 + 1))
    assert len(api.calls) == 4


async def test_no_on_demand_credits_leave_a_metered_source_to_its_schedule(db, odds_db):
    await add_game(db, YESTERDAY, m(-20 * 60))
    await add_game(db)
    feed, api = mornings_feed(), paid()
    odds = service(
        db, odds_db, feed, api, fallback="the-odds-api", api_key="k", on_demand_credits_per_day=0
    )
    board = await odds.fresh_quotes(m(-700))
    assert api.calls == [] and board.problem == NO_PRICES  # the feed's reason
    await odds.scheduled_refresh(m(-600))
    assert len(api.calls) == 1
    alone = paid()  # the provider itself
    alone_db = await cache.open_cache(":memory:")
    odds = service(db, alone_db, alone, provider="the-odds-api", on_demand_credits_per_day=0)
    assert (await odds.fresh_quotes(m(-700))).problem == ON_DEMAND_SPENT
    assert alone.calls == []


async def test_a_feed_pricing_only_started_games_says_there_are_no_prices(db, odds_db):
    await add_game(db, YESTERDAY, m(-20 * 60))
    await add_game(db)
    feed = mornings_feed()
    odds = service(db, odds_db, feed)
    first = await odds.fresh_quotes(m(-300))
    assert len(feed.calls) == 1 and (first.quotes, first.problem) == ((), NO_PRICES)
    again = await odds.fresh_quotes(m(-295))  # called moments ago: still why, not "fresh"
    assert len(feed.calls) == 1 and (again.quotes, again.problem) == ((), NO_PRICES)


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
    assert lines[-2:] == [
        "the-odds-api credits this month: 42 used, 458 left of 500 "
        "(100 kept for on-demand refreshes)",
        "Player props: off ([odds] prop_markets is empty)",  # no props source given
    ]


async def test_prune_drops_started_events(db, odds_db):
    await add_game(db)
    odds = service(db, odds_db, nhl())
    await odds.scheduled_refresh(m(-600))
    assert await odds.prune(m(60)) == 0
    assert await odds.prune(m(60 * 25)) == 1


# ---- player props (vezina-bra) ------------------------------------------------

BOS_PLAYER, TOR_PLAYER = 8477956, 8479318  # David Pastrnak, Auston Matthews
ROSTERS = {
    "BOS": {
        "forwards": [
            {
                "id": BOS_PLAYER,
                "firstName": {"default": "David"},
                "lastName": {"default": "Pastrnak"},
                "positionCode": "R",
            }
        ]
    },
    "TOR": {
        "forwards": [
            {
                "id": TOR_PLAYER,
                "firstName": {"default": "Auston"},
                "lastName": {"default": "Matthews"},
                "positionCode": "C",
            }
        ]
    },
}


@dataclass
class FakePropsSource:
    """The Odds API's props side: calls counted; `fail` / `empty` / `listed`
    change its answers."""

    name: str = THE_ODDS_API
    metered: bool = True
    key: str = "k"
    fail: Exception | None = None
    empty: bool = False
    unusable: bool = False  # props that cost credits, but none survived parsing
    listed: bool = True  # whether its event list has the games
    events_fail: Exception | None = None  # raised by the event list
    used: int = 0
    calls: list[tuple[str, tuple[str, ...], tuple[int, ...]]] = field(default_factory=list)
    event_lists: int = 0

    def available(self) -> str | None:
        return None if self.key else "no key"

    def props_cost(self, markets) -> int:
        return len(set(markets))

    async def events(self, games):
        self.event_lists += 1
        if self.events_fail is not None:
            raise self.events_fail
        events = tuple(
            Event(self.name, f"ev{g.game_id}", g.away, g.home, g.start, g.game_id)
            for g in games
            if self.listed
        )
        return Fetched(self.name, "/events", Usage(0, self.used, None), events, kind=cache.EVENTS)

    async def props(self, event, markets, players):
        self.calls.append((event.event_id, tuple(markets), tuple(p.nhl_id for p in players)))
        if self.fail is not None:
            raise self.fail
        cost = 0 if self.empty else 2
        self.used += cost
        rows = (
            ()
            if self.empty or self.unusable
            else (
                cache.PropPrice(
                    event.event_id, "points", TOR_PLAYER, "Auston Matthews", "over", 1.5, 1950, "dk"
                ),
                cache.PropPrice(
                    event.event_id,
                    "points",
                    TOR_PLAYER,
                    "Auston Matthews",
                    "under",
                    1.5,
                    1870,
                    "dk",
                ),
            )
        )
        return Fetched(
            self.name,
            f"/events/{event.event_id}/odds",
            Usage(cost, self.used, None),
            (event,),
            markets=("points",),
            kind=cache.PROPS,
            props=rows,
            event_id=event.event_id,
        )

    async def close(self) -> None:
        pass


async def fake_rosters(team: str) -> dict:
    return ROSTERS[team]


def props_service(db, odds_db, source, *, rosters=fake_rosters, **odds) -> OddsService:
    config = Config(odds=OddsConfig(**odds), parlays=ParlaysConfig(bet_max_age_minutes=60))
    return OddsService(config, db, odds_db, {NHL_FEED: nhl()}, props_source=source, rosters=rosters)


GAME_AT_D = NHLGame(GAME, "BOS", "TOR", D)


async def test_props_are_fetched_on_request_then_reused_while_fresh(db, odds_db):
    await add_game(db)
    source = FakePropsSource()
    odds = props_service(db, odds_db, source)
    board = await odds.fresh_props(GAME_AT_D, m(-120))
    assert board.problem is None and board.fetched_at == m(-120)
    assert {(q.prop.outcome, q.prop.odds_milli) for q in board.quotes} == {
        ("over", 1950),
        ("under", 1870),
    }
    # the event id from the free event list; both teams' players to match
    assert source.event_lists == 1
    assert source.calls == [(f"ev{GAME}", OddsConfig().prop_markets, (BOS_PLAYER, TOR_PLAYER))]
    # fresh for bet_max_age_minutes: no other call (nor event list)
    again = await odds.fresh_props(GAME_AT_D, m(-70))
    assert again.quotes == board.quotes and len(source.calls) == 1 and source.event_lists == 1
    assert [q.prop.player_id for q in await odds.prop_quotes(m(-70))] == [TOR_PLAYER] * 2
    # older: fetched again
    await odds.fresh_props(GAME_AT_D, m(-59))
    assert len(source.calls) == 2
    # a props call isn't a game-lines refresh, and the lines' ledger is untouched
    assert not await odds.is_fresh(m(-59))
    assert await odds.last_call(odds.primary) is None


async def test_props_only_near_puck_drop_and_before_it(db, odds_db):
    await add_game(db)
    source = FakePropsSource()
    odds = props_service(db, odds_db, source)
    early = await odds.fresh_props(GAME_AT_D, m(-8 * 60 - 1))
    assert early.problem == "Player props open 8 hours before puck drop." and early.quotes == ()
    started = await odds.fresh_props(GAME_AT_D, m(0))
    assert started.problem == PROPS_STARTED
    assert source.calls == [] and source.event_lists == 0


async def test_props_off_without_markets_or_key(db, odds_db):
    await add_game(db)
    assert (await props_service(db, odds_db, None).fresh_props(GAME_AT_D, m(-60))).problem == (
        PROPS_OFF
    )
    keyless = FakePropsSource(key="")
    board = await props_service(db, odds_db, keyless).fresh_props(GAME_AT_D, m(-60))
    assert board.problem == PROPS_OFF and keyless.calls == []


async def test_an_unlisted_game_or_unreadable_rosters_cost_nothing(db, odds_db):
    await add_game(db)
    unlisted = FakePropsSource(listed=False)
    odds = props_service(db, odds_db, unlisted)
    assert (await odds.fresh_props(GAME_AT_D, m(-60))).problem == PROPS_NOT_LISTED
    # the free event list is asked at most every min_refresh_minutes
    await odds.fresh_props(GAME_AT_D, m(-50))
    assert unlisted.event_lists == 1
    await odds.fresh_props(GAME_AT_D, m(-45))
    assert unlisted.event_lists == 2 and unlisted.calls == []

    async def down(team):
        raise httpx.ConnectError("NHL down")

    source = FakePropsSource()
    odds = props_service(db, odds_db, source, rosters=down)
    assert (await odds.fresh_props(GAME_AT_D, m(-30))).problem == PROPS_ROSTERS
    assert source.event_lists == 1 and source.calls == []  # the list is free; props aren't


async def test_an_empty_answer_is_asked_again_after_min_refresh_minutes(db, odds_db):
    await add_game(db)
    source = FakePropsSource(empty=True)
    odds = props_service(db, odds_db, source)
    assert (await odds.fresh_props(GAME_AT_D, m(-120))).problem == PROPS_NONE
    await odds.fresh_props(GAME_AT_D, m(-110))  # moments later: not again
    assert len(source.calls) == 1
    source.empty = False
    board = await odds.fresh_props(GAME_AT_D, m(-105))
    assert len(source.calls) == 2 and board.problem is None and len(board.quotes) == 2


async def test_a_paid_answer_with_nothing_usable_is_not_bought_again_while_fresh(db, odds_db):
    await add_game(db)
    source = FakePropsSource(unusable=True)
    odds = props_service(db, odds_db, source)
    assert (await odds.fresh_props(GAME_AT_D, m(-120))).problem == PROPS_NONE
    assert (await odds.fresh_props(GAME_AT_D, m(-100))).problem == PROPS_NONE
    assert len(source.calls) == 1  # past min_refresh_minutes, within bet_max_age_minutes
    source.unusable = False
    board = await odds.fresh_props(GAME_AT_D, m(-59))  # stale: bought again
    assert len(source.calls) == 2 and board.problem is None and len(board.quotes) == 2


async def test_props_never_touch_the_reserve(db, odds_db):
    await add_game(db)
    # the provider says 400 of 500 are used: 100 left, all of it the reserve
    await cache.save_fetch(
        odds_db, THE_ODDS_API, at=m(-300), endpoint="/odds", markets=(), usage=Usage(3, 400, 100)
    )
    source = FakePropsSource(used=400)  # every answer reports the account's count
    odds = props_service(db, odds_db, source)
    assert (await odds.fresh_props(GAME_AT_D, m(-60))).problem == MONTH_SPENT
    assert source.calls == []


async def test_props_spend_at_most_the_days_allowance(db, odds_db):
    await add_game(db)
    source = FakePropsSource()
    # 5 markets: 5 credits at worst a call, against 11 a day
    odds = props_service(db, odds_db, source, props_credits_per_day=11)
    await cache.save_fetch(
        odds_db,
        THE_ODDS_API,
        at=m(-300),
        endpoint="/events/x/odds",
        markets=("points",),
        usage=Usage(5, 5, None),
        kind=cache.PROPS,
        event_id="x",
    )
    first = await odds.fresh_props(GAME_AT_D, m(-200))  # 5 spent + 5 <= 11
    assert len(source.calls) == 1 and first.problem is None
    # 80 minutes later its props are stale; 5 + 2 spent since + 5 > 11: no call
    later = await odds.fresh_props(GAME_AT_D, m(-120))
    assert later.problem == PROPS_DAY_SPENT and later.quotes == ()
    assert len(source.calls) == 1
    status = status_lines(await odds.status(m(-120)), m(-120))
    assert status[-1] == (
        "Player props: 7 credits in the last 24 h, 11 allowed "
        "(up to 5 a game, 8 h before puck drop, on request)"
    )
    # 24 hours after those calls the window is clear again (well before the game)
    next_day = NHLGame(GAME + 1, "BOS", "TOR", m(60 * 24))
    await add_game(db, GAME + 1, m(60 * 24))
    source.listed = True
    await odds.fresh_props(next_day, m(60 * 24 - 120))
    assert len(source.calls) == 2


async def test_a_refused_key_stops_props_and_the_game_lines(db, odds_db):
    await add_game(db)
    refused = FetchError(THE_ODDS_API, "/events/x/odds", "HTTP 401: bad key", halt=True)
    source = FakePropsSource(fail=refused)
    feed = nhl()
    config = Config(odds=OddsConfig(fallback=THE_ODDS_API, api_key="k"))
    api = paid()
    odds = OddsService(
        config,
        db,
        odds_db,
        {NHL_FEED: feed, THE_ODDS_API: api},
        props_source=source,
        rosters=fake_rosters,
    )
    assert (await odds.fresh_props(GAME_AT_D, m(-60))).problem == PROPS_UNAVAILABLE
    assert odds.problem(api, m(-30)) is not None  # the same key: halted for both
    assert (await odds.fresh_props(GAME_AT_D, m(-30))).problem == PROPS_UNAVAILABLE
    assert len(source.calls) == 1
    row = await odds_db.fetchone(
        "SELECT kind, event_id, status FROM odds_fetches WHERE kind = ?", (cache.PROPS,)
    )
    assert dict(row) == {"kind": "props", "event_id": f"ev{GAME}", "status": "HTTP 401: bad key"}


def test_the_props_source_is_the_odds_api_client():
    from vezina.odds.service import make_props_source
    from vezina.odds.the_odds_api import TheOddsAPI

    providers = make_providers(OddsConfig(fallback=THE_ODDS_API, api_key="k"))
    assert make_props_source(OddsConfig(api_key="k"), providers) is providers[THE_ODDS_API]
    alone = make_props_source(OddsConfig(), make_providers(OddsConfig()))
    assert isinstance(alone, TheOddsAPI) and alone.available() is not None  # no key
    assert make_props_source(OddsConfig(prop_markets=()), providers) is None


async def test_an_event_the_api_no_longer_has_is_looked_up_again(db, odds_db):
    await add_game(db)
    gone = FetchError(THE_ODDS_API, "/events/x/odds", "HTTP 404")
    source = FakePropsSource(fail=gone)
    odds = props_service(db, odds_db, source)
    assert (await odds.fresh_props(GAME_AT_D, m(-120))).problem == PROPS_UNAVAILABLE
    assert await cache.provider_event(odds_db, THE_ODDS_API, GAME) is None  # forgotten
    assert odds.problem(source, m(-100)) is None  # a 404 halts nothing
    source.fail = None
    board = await odds.fresh_props(GAME_AT_D, m(-100))  # listed again, then fetched
    assert board.problem is None and source.event_lists == 2 and len(source.calls) == 2
    row = await odds_db.fetchone("SELECT markets FROM odds_fetches WHERE status = 'HTTP 404'")
    assert row["markets"] == "anytime_goal,points,assists,shots,saves"  # the bets' names


async def test_unexpected_props_failures_are_counted_and_not_retried_at_once(db, odds_db):
    """A bug or an answer nobody foresaw, in the event list or a props call, is
    in the ledger like any failed call (a props call at its worst cost)."""
    await add_game(db)
    source = FakePropsSource(events_fail=TypeError("list"))
    odds = props_service(db, odds_db, source)
    assert (await odds.fresh_props(GAME_AT_D, m(-120))).problem == PROPS_NOT_LISTED
    await odds.fresh_props(GAME_AT_D, m(-115))  # within min_refresh_minutes: not again
    assert source.event_lists == 1
    source.events_fail, source.fail = None, TypeError("props")
    assert (await odds.fresh_props(GAME_AT_D, m(-100))).problem == PROPS_UNAVAILABLE
    assert len(source.calls) == 1
    rows = await odds_db.fetchall(
        "SELECT kind, endpoint, cost, event_id, status FROM odds_fetches ORDER BY id"
    )
    assert [tuple(r) for r in rows] == [
        (cache.EVENTS, "?", None, None, "error: TypeError('list')"),
        (cache.EVENTS, "/events", 0, None, "ok"),
        (cache.PROPS, "?", 5, f"ev{GAME}", "error: TypeError('props')"),  # 5 markets
    ]


async def test_the_configured_service_offers_props_only_with_a_key_and_markets(db, odds_db):
    from vezina.odds.the_odds_api import TheOddsAPI

    keyed = OddsService(Config(odds=OddsConfig(api_key="k")), db, odds_db)
    assert isinstance(keyed.props_source, TheOddsAPI) and keyed.props_offered()
    keyless = OddsService(Config(), db, odds_db)
    assert keyless.props_source is not None and not keyless.props_offered()
    status = status_lines(await keyless.status(m(-60)), m(-60))
    assert status[-1] == "Player props: unavailable: no ODDS_API_KEY is set (in .env)"
    off = OddsService(Config(odds=OddsConfig(api_key="k", prop_markets=())), db, odds_db)
    assert off.props_source is None and not off.props_offered()
    for service_ in (keyed, keyless, off):
        await service_.close()
