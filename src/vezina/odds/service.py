"""Keeping the odds cache filled: scheduled and on-demand refreshes, within budget.

`OddsService` owns the configured providers ([odds] provider and fallback,
vezina.odds.providers) and calls them:

- `scheduled_refresh(now)`: the parlays cog's loop, every few minutes; calls
  a source only when vezina.odds.schedule says a refresh is due (game days
  only) and, for a metered source, the month's budget less the reserve allows.
- `fresh_quotes(now)`: for /odds and placing (vezina-dp1.7): when no game
  not started has prices at most [parlays] bet_max_age_minutes old (a call
  that priced only started games doesn't count: the NHL feed lists the day
  before's games until late morning, vezina-8jl), refresh first if allowed
  (the reserve may be used; a metered source only when a game starts within
  ON_DEMAND_METERED, and only within [odds] on_demand_credits_per_day over
  24 hours, the ledger's on_demand calls; the fallback even when the
  provider was called moments ago), then return the cached prices no older
  than that, how old they are and, if they couldn't be refreshed, why.
- `status(now)`: what moderators see (`status_lines`): the source, its last
  and next call, the credits used and left this month.

One call at a time (a lock); at most one per source every
[odds] min_refresh_minutes, failed calls included. The fallback is asked only
when the provider failed or priced none of the upcoming games, and only if it
has a key. Every call, failed ones too, goes to the cache's quota ledger. A
spent quota stops calls to that source until the next month, a bad key until
a restart (after fixing the key); a rate limit (HTTP 429 with credits left)
for the provider's back-off, then the next scheduled call goes ahead.

Player props (vezina-bra) come from The Odds API only (`props_source`, the
provider's or the fallback's client if it is one), one game at a time and
only on request: `fresh_props(game)` (/props, or a prop bet on props
older than bet_max_age_minutes) calls it when the game starts within [odds]
props_hours_before, its props weren't fetched in the last
min_refresh_minutes (nor bought in the last bet_max_age_minutes, even if none
of them was usable), the call's worst cost leaves the month's `reserve`
untouched and fits the day's allowance (schedule.props_allowance over the
last 24 hours). The game's event id comes from the cache, else from the
API's free event list (at most every min_refresh_minutes); its players from
the NHL's rosters of both teams (`rosters`, kept ROSTER_TTL). A props call
is paced and halted like the source's other calls (a 401 or a spent quota
stops both).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx

from vezina.config import Config, OddsConfig
from vezina.contracts.players import Player, parse_roster
from vezina.db import Database
from vezina.games import store as games_store
from vezina.games.lifecycle import State
from vezina.odds import cache, schedule
from vezina.odds.cache import EVENTS, LINES, PROPS, Event, PropQuote, Quote, Usage
from vezina.odds.nhl_feed import NHLPartnerFeed
from vezina.odds.providers import (
    MARKETS,
    MATCH_WINDOW,
    NHL_FEED,
    THE_ODDS_API,
    Fetched,
    FetchError,
    NHLGame,
    Provider,
)
from vezina.odds.the_odds_api import PROP_API_MARKETS, TheOddsAPI

log = logging.getLogger(__name__)

LOOKAHEAD = timedelta(days=8)  # NHL games to match events against (the schedule is weekly)
KEEP_EVENTS = timedelta(days=1)  # cached events are pruned this long after their start
UNAVAILABLE = "Odds are unavailable right now."
NO_PRICES = "The odds source has no prices right now; try again later."
CHECKED_RECENTLY = "The odds were checked moments ago."
MONTH_SPENT = "This month's odds budget is spent."
# a metered source is called on demand only when a game starts this soon (owner
# decision, 2026-12-25): off days and breaks spend no credits on requests
ON_DEMAND_METERED = timedelta(hours=24)
NO_GAME_SOON = "No game starts within a day; the odds are refreshed on game days."
ON_DEMAND_SPENT = "Today's budget for refreshing the odds on request is spent; try again later."
# player props (member-facing reasons they aren't there)
PROPS_OFF = "Player props aren't offered here."
PROPS_UNAVAILABLE = "Player props are unavailable right now; try again later."
PROPS_STARTED = "That game has started: bets close at puck drop."
PROPS_NOT_YET = "Player props open {hours} hours before puck drop."
PROPS_NOT_LISTED = "The odds source doesn't list this game yet; try again later."
PROPS_NONE = "No player props for this game yet; try again later."
PROPS_ROSTERS = "Couldn't reach the NHL for the rosters; try again in a minute."
PROPS_DAY_SPENT = "Today's player props budget is spent; try again tomorrow."
ROSTER_TTL = timedelta(hours=6)  # a team's roster, to match players, is reused this long
EVENT_LIST_TTL = timedelta(hours=6)  # an event id is looked up again in the list after this
DAY = timedelta(hours=24)  # the props allowance's window

# a team's NHL roster (vezina.nhl.client NHLClient.roster): /roster/<team>/current
Rosters = Callable[[str], Awaitable[dict[str, Any]]]


class PropsSource(Protocol):
    """The player props source: The Odds API (vezina.odds.the_odds_api)."""

    name: str
    metered: bool

    def available(self) -> str | None: ...

    def props_cost(self, markets: Sequence[str]) -> int: ...

    async def events(self, games: Sequence[NHLGame]) -> Fetched: ...

    async def props(
        self, event: Event, markets: Sequence[str], players: Sequence[Player]
    ) -> Fetched: ...

    async def close(self) -> None: ...


def make_providers(config: OddsConfig) -> dict[str, Provider]:
    """Every provider the config names, by name."""
    made: dict[str, Provider] = {}
    for name in {config.provider, config.fallback} - {""}:
        if name == NHL_FEED:
            made[name] = NHLPartnerFeed(country=config.nhl_country)
        elif name == THE_ODDS_API:
            made[name] = TheOddsAPI(api_key=config.api_key, bookmakers=config.bookmakers)
    return made


def make_props_source(config: OddsConfig, providers: Mapping[str, Provider]) -> TheOddsAPI | None:
    """The Odds API client for player props: the provider's or fallback's if
    one is The Odds API, else a new one; None with no [odds] prop_markets."""
    if not config.prop_markets:
        return None
    found = providers.get(THE_ODDS_API)
    if isinstance(found, TheOddsAPI):
        return found
    return TheOddsAPI(api_key=config.api_key, bookmakers=config.bookmakers)


def unforeseen_error(provider: str, exc: Exception, usage: Usage | None = None) -> FetchError:
    """A call that failed in a way nobody foresaw (a bug, an odd answer), as
    a FetchError for the ledger: it halts nothing."""
    return FetchError(provider, "?", f"error: {exc!r}"[:200], usage=usage)


def _until_text(until: datetime) -> str:
    """A halt's end: the date for a month's end (midnight UTC), else to the minute."""
    until = until.astimezone(UTC)
    if (until.hour, until.minute, until.second) == (0, 0, 0):
        return f"{until:%Y-%m-%d}"
    return f"{until:%Y-%m-%d %H:%M} UTC"


def best_quotes(
    quotes: Sequence[Quote], primary: str, fresh_since: datetime | None = None
) -> list[Quote]:
    """Per game and market, the quotes of the one fetch seen most recently (the
    primary on a tie): two sources, or two events of one game, never mix within
    a market. Quotes fetched before `fresh_since` are left out first: a
    market's old prices never stand in for the ones a later fetch dropped."""
    if fresh_since is not None:
        quotes = [q for q in quotes if q.fetched_at >= fresh_since]
    newest: dict[tuple[int | None, str], tuple[datetime, bool, str, str]] = {}
    for q in quotes:
        key = (q.event.nhl_game_id, q.price.market)
        rank = (q.fetched_at, q.event.provider == primary, q.event.provider, q.event.event_id)
        if key not in newest or rank > newest[key]:
            newest[key] = rank
    return [
        q
        for q in quotes
        if newest[(q.event.nhl_game_id, q.price.market)]
        == (q.fetched_at, q.event.provider == primary, q.event.provider, q.event.event_id)
    ]


@dataclass(frozen=True)
class OddsBoard:
    """What /odds and placing work from."""

    quotes: tuple[Quote, ...]  # fresh, of games not started, one fetch per game and market
    # when the oldest of those prices was fetched (no prices: the newest
    # successful call; None: never)
    fetched_at: datetime | None
    problem: str | None  # member-facing: why they weren't refreshed, when they're stale

    def age(self, now: datetime) -> timedelta | None:
        return now - self.fetched_at if self.fetched_at else None


@dataclass(frozen=True)
class PropBoard:
    """One game's player props, for /props and placing a prop leg."""

    game_id: int
    quotes: tuple[PropQuote, ...]  # at most bet_max_age_minutes old
    fetched_at: datetime | None  # when the oldest of them was fetched; None: none
    problem: str | None  # member-facing: why there are none (or they couldn't be refreshed)

    def age(self, now: datetime) -> timedelta | None:
        return now - self.fetched_at if self.fetched_at else None


@dataclass(frozen=True)
class OddsStatus:
    """The moderator summary (`status_lines`)."""

    provider: str
    fallback: str | None
    problem: str | None  # why the provider can't be called (no key, halted)
    last_call: datetime | None
    last_result: str | None  # "ok" or what went wrong
    last_ok: datetime | None
    next_call: datetime | None  # None: no game day ahead
    metered: str | None  # the budgeted source among provider and fallback
    credits_used: int = 0
    credits_left: int = 0
    credits_limit: int = 0
    reserve: int = 0
    props: str = ""  # how player props stand (status_lines' last line)


def _when(at: datetime | None, now: datetime) -> str:
    if at is None:
        return "never"
    stamp = f"<t:{int(at.timestamp())}:R>"
    return "now" if abs((at - now).total_seconds()) < 60 else stamp


def status_lines(status: OddsStatus, now: datetime) -> list[str]:
    """The moderator summary as lines (Discord timestamps)."""
    source = status.provider + (f" (fallback {status.fallback})" if status.fallback else "")
    lines = [f"Odds source: {source}"]
    if status.problem:
        lines.append(f"Unavailable: {status.problem}")
    result = f" ({status.last_result})" if status.last_result else ""
    lines.append(f"Last call: {_when(status.last_call, now)}{result}")
    lines.append(f"Last good odds: {_when(status.last_ok, now)}")
    upcoming = _when(status.next_call, now) if status.next_call else "no game day ahead"
    lines.append(f"Next scheduled call: {upcoming}")
    if status.metered:
        lines.append(
            f"{status.metered} credits this month: {status.credits_used} used, "
            f"{status.credits_left} left of {status.credits_limit} "
            f"({status.reserve} kept for on-demand refreshes)"
        )
    if status.props:
        lines.append(f"Player props: {status.props}")
    return lines


class OddsService:
    def __init__(
        self,
        config: Config,
        db: Database,
        odds_db: Database,
        providers: Mapping[str, Provider] | None = None,
        *,
        props_source: PropsSource | None = None,
        rosters: Rosters | None = None,
    ) -> None:
        """`providers` (tests) default to the config's, and so does
        `props_source` without them (given `providers`, no props unless
        `props_source` is given too); `rosters` fetches a team's NHL roster
        (player props need it)."""
        self.config = config.odds
        self.max_age = timedelta(minutes=config.parlays.bet_max_age_minutes)
        self.min_gap = timedelta(minutes=config.odds.min_refresh_minutes)
        self.db = db
        self.odds_db = odds_db
        if providers is None:
            self.providers = make_providers(config.odds)
            if props_source is None:
                props_source = make_props_source(config.odds, self.providers)
        else:
            self.providers = dict(providers)
        self.props_source = props_source
        self.rosters = rosters
        self.roster_cache: dict[str, tuple[datetime, list[Player]]] = {}  # team -> fetched
        self.primary = self.providers[config.odds.provider]
        fallback = self.providers.get(config.odds.fallback) if config.odds.fallback else None
        self.fallback = fallback if fallback is not None and fallback.available() is None else None
        # source -> (why, until when; None = until a restart)
        self.halted: dict[str, tuple[str, datetime | None]] = {}
        self.lock = asyncio.Lock()
        if (problem := self.primary.available()) is not None:
            log.warning("odds: %s can't be used: %s", self.primary.name, problem)

    async def close(self) -> None:
        for provider in self.providers.values():
            await provider.close()
        if self.props_source is not None and self.props_source not in self.providers.values():
            await self.props_source.close()

    def sources(self) -> list[Provider]:
        return [p for p in (self.primary, self.fallback) if p is not None]

    def problem(self, provider: Provider | PropsSource, now: datetime) -> str | None:
        """Why `provider` can't be called now (no key, halted), or None."""
        if (missing := provider.available()) is not None:
            return missing
        halted = self.halted.get(provider.name)
        if halted is None:
            return None
        why, until = halted
        if until is not None and now >= until:
            del self.halted[provider.name]
            return None
        return f"stopped after {why}" + (f" until {_until_text(until)}" if until else "")

    # ---- inputs -----------------------------------------------------------

    async def nhl_games(self, now: datetime) -> list[NHLGame]:
        """The games table's games around now (to match provider events)."""
        rows = await games_store.in_states(
            self.db, [s.value for s in State], now - MATCH_WINDOW, now + LOOKAHEAD
        )
        return [NHLGame(r.game_id, r.away, r.home, r.start_utc) for r in rows]

    async def bet_games(self, now: datetime) -> list[NHLGame]:
        """The games bets may be on (/props, a slip's player bets, placing):
        `nhl_games`, which the odds calls go by; with [bot] debug, the example
        games too (vezina.parlays.example ExampleOdds)."""
        return await self.nhl_games(now)

    async def credits(self, provider: Provider | PropsSource, now: datetime) -> tuple[int, int]:
        """(used, left) of a metered source this month, every kind of call."""
        used = await cache.used_this_month(self.odds_db, now, provider=provider.name)
        reported = await cache.latest_usage(
            self.odds_db, provider=provider.name, since=cache.month_start(now)
        )
        left = schedule.credits_left(self.config.requests_per_month, used, reported)
        return self.config.requests_per_month - left, left

    async def on_demand_allows(self, provider: Provider, now: datetime) -> bool:
        """Whether a call to a metered `provider` on a member's request fits
        [odds] on_demand_credits_per_day: what such calls to metered sources
        spent in the last 24 hours (the ledger's on_demand calls), plus this
        call's cost."""
        since = now - DAY
        spent = 0
        for source in self.sources():
            if source.metered:
                spent += await cache.credits_used(
                    self.odds_db, since, provider=source.name, kind=LINES, on_demand=True
                )
        return spent + provider.cost <= self.config.on_demand_credits_per_day

    async def last_call(self, provider: Provider) -> datetime | None:
        return await cache.newest_fetch(self.odds_db, ok_only=False, provider=provider.name)

    # ---- deciding ---------------------------------------------------------

    async def refusal(
        self, provider: Provider, starts: Sequence[datetime], now: datetime, *, on_demand: bool
    ) -> str | None:
        """Why `provider` isn't called now (member-facing for on-demand), or None."""
        if self.problem(provider, now) is not None:
            return UNAVAILABLE
        last = await self.last_call(provider)
        if last is not None and now - last < self.min_gap:
            return CHECKED_RECENTLY
        if not on_demand:
            cfg = self.config
            if provider.metered:
                targets = schedule.refresh_targets(
                    starts, cfg.refresh_minutes_before_first, cfg.refresh_minutes_before_wave
                )
                due = schedule.metered_due(targets, last, now, self.min_gap)
            else:
                windows = schedule.free_windows(starts, cfg.refresh_minutes_before_first)
                due = schedule.free_due(windows, last, now, self.min_gap)
            if not due:
                return "No refresh is due."
        elif provider.metered and not any(now < s <= now + ON_DEMAND_METERED for s in starts):
            return NO_GAME_SOON
        elif provider.metered and not await self.on_demand_allows(provider, now):
            return ON_DEMAND_SPENT
        if provider.metered:
            _, left = await self.credits(provider, now)
            if not schedule.budget_allows(
                left, provider.cost, self.config.reserve, on_demand=on_demand
            ):
                return MONTH_SPENT
        return None

    # ---- calling ----------------------------------------------------------

    async def failed(
        self,
        exc: FetchError,
        now: datetime,
        *,
        markets: Sequence[str],
        kind: str = LINES,
        event_id: str | None = None,
        on_demand: bool = False,
    ) -> None:
        """Record a failed call in the ledger and stop calling its source when
        it says so (a rate limit, a bad key, the quota spent)."""
        await cache.save_fetch(
            self.odds_db,
            exc.provider,
            at=now,
            endpoint=exc.endpoint,
            markets=markets,
            usage=exc.usage,
            status=exc.status,
            kind=kind,
            event_id=event_id,
            on_demand=on_demand,
        )
        if exc.retry_after is not None:
            until = now + exc.retry_after
            self.halted[exc.provider] = (exc.status, until)
            log.warning(
                "odds: %s rate-limited (%s); no calls until %s", exc.provider, exc.status, until
            )
        elif exc.halt:
            # a bad key waits for a restart (with the fixed key); a spent
            # quota for the next month
            quota = "401" not in exc.status or "quota" in exc.status.lower()
            stop = schedule.month_end(now) if quota else None
            self.halted[exc.provider] = (exc.status, stop)
            log.error(
                "odds: %s refused (%s); no more calls until %s",
                exc.provider,
                exc.status,
                stop or "a restart",
            )
        else:
            log.warning("odds: %s failed: %s", exc.provider, exc.status)

    async def call(
        self, provider: Provider, games: Sequence[NHLGame], now: datetime, *, on_demand: bool
    ) -> Fetched | None:
        """One call (on a member's request or not), recorded in the ledger
        whatever happens; None if it failed."""
        try:
            fetched = await provider.fetch(games)
        except FetchError as exc:
            await self.failed(exc, now, markets=MARKETS, on_demand=on_demand)
            return None
        except Exception as exc:  # a bug or a response nobody foresaw: still counted
            log.exception("odds: %s failed unexpectedly", provider.name)
            failure = unforeseen_error(provider.name, exc, Usage(cost=provider.cost))
            await self.failed(failure, now, markets=MARKETS, on_demand=on_demand)
            return None
        await cache.save_fetch(
            self.odds_db,
            fetched.provider,
            at=now,
            endpoint=fetched.endpoint,
            markets=fetched.markets,
            usage=fetched.usage,
            events=fetched.events,
            prices=fetched.prices,
            on_demand=on_demand,
        )
        log.info(
            "odds: %s: %d games, %d prices",
            provider.name,
            len(fetched.events),
            len(fetched.prices),
        )
        return fetched

    @staticmethod
    def priced(fetched: Fetched, now: datetime) -> bool:
        """Whether the call priced at least one NHL game not yet started."""
        upcoming = {
            e.event_id
            for e in fetched.events
            if e.nhl_game_id is not None and e.commence_time > now
        }
        return any(p.event_id in upcoming for p in fetched.prices)

    async def refresh(self, now: datetime, *, on_demand: bool) -> str | None:
        """Call the provider (then the fallback if it failed or priced nothing)
        when allowed. None when new prices came in, else why not."""
        async with self.lock:
            if on_demand and await self.is_fresh(now):
                return None  # another request refreshed while this one waited
            games = await self.nhl_games(now)
            if not any(g.start > now for g in games):
                return "There are no upcoming games to price."
            # the call times come from the whole game day: a game day's later
            # waves aren't its first puck drop once the first wave has started
            starts = [g.start for g in games]
            why = await self.refusal(self.primary, starts, now, on_demand=on_demand)
            if why is None:
                if await self.call_priced(self.primary, games, now, on_demand=on_demand):
                    return None
                why = NO_PRICES
            elif self.problem(self.primary, now) is None:
                if not on_demand:
                    return why  # not due, or asked moments ago: the fallback waits too
                # on demand no game to come has fresh prices (`is_fresh`): the
                # provider's last call failed or priced none (the NHL feed lists
                # the day before's games until late morning), so the fallback is asked
                if why == CHECKED_RECENTLY and await self.last_call_ok(self.primary):
                    why = NO_PRICES
            fallback = self.fallback
            if (
                fallback is not None
                and await self.refusal(fallback, starts, now, on_demand=on_demand) is None
                and await self.call_priced(fallback, games, now, on_demand=on_demand)
            ):
                return None
            return why

    async def call_priced(
        self, provider: Provider, games: Sequence[NHLGame], now: datetime, *, on_demand: bool
    ) -> bool:
        """`call`, and whether it priced an upcoming game."""
        fetched = await self.call(provider, games, now, on_demand=on_demand)
        return fetched is not None and self.priced(fetched, now)

    async def last_call_ok(self, provider: Provider) -> bool:
        """Whether `provider`'s last call succeeded (false before the first)."""
        last = await self.last_call(provider)
        ok = await cache.newest_fetch(self.odds_db, provider=provider.name)
        return last is not None and ok == last

    async def is_fresh(self, now: datetime) -> bool:
        """Whether a game not started has cached prices at most
        bet_max_age_minutes old. A recent call that priced only started games
        (the NHL feed's morning listing of the day before's) doesn't count,
        nor do ExampleOdds' example prices (not in the cache)."""
        since = now - self.max_age
        return any(q.fetched_at >= since for q in await cache.upcoming_quotes(self.odds_db, now))

    async def scheduled_refresh(self, now: datetime | None = None) -> str | None:
        """The loop's tick: a refresh when one is due (see `refresh`)."""
        return await self.refresh(now or datetime.now(UTC), on_demand=False)

    async def quotes(self, now: datetime) -> list[Quote]:
        """The cached prices of games not started, at most bet_max_age_minutes
        old (see best_quotes)."""
        quotes = await cache.upcoming_quotes(self.odds_db, now)
        return best_quotes(quotes, self.primary.name, fresh_since=now - self.max_age)

    async def fresh_quotes(self, now: datetime | None = None) -> OddsBoard:
        """The cached prices of games not started, refreshed first when none
        is at most bet_max_age_minutes old (`is_fresh`) and a call is allowed."""
        now = now or datetime.now(UTC)
        problem: str | None = None
        if not await self.is_fresh(now):
            problem = await self.refresh(now, on_demand=True)
        if await self.is_fresh(now):
            problem = None
        quotes = await self.quotes(now)
        if quotes:
            fetched_at: datetime | None = min(q.fetched_at for q in quotes)
        else:
            fetched_at = await cache.newest_fetch(self.odds_db)
        return OddsBoard(tuple(quotes), fetched_at, problem)

    async def prune(self, now: datetime) -> int:
        return await cache.prune(self.odds_db, now - KEEP_EVENTS)

    # ---- player props -----------------------------------------------------

    def props_offered(self) -> bool:
        """Whether player props can be fetched at all (prop markets and a key)."""
        return self.props_source is not None and self.props_source.available() is None

    async def prop_quotes(self, now: datetime, game_id: int | None = None) -> list[PropQuote]:
        """The cached player props of games not started (or of `game_id`), at
        most bet_max_age_minutes old. No call is made."""
        source = self.props_source
        if source is None:
            return []
        quotes = await cache.upcoming_props(self.odds_db, now, game_id=game_id)
        since = now - self.max_age
        return [q for q in quotes if q.event.provider == source.name and q.fetched_at >= since]

    async def fresh_props(self, game: NHLGame, now: datetime | None = None) -> PropBoard:
        """The game's player props, fetched first when none were fetched in the
        last bet_max_age_minutes and a call is allowed (see the module)."""
        now = now or datetime.now(UTC)
        problem = await self.refresh_props(game, now)
        quotes = await self.prop_quotes(now, game.game_id)
        if quotes:
            problem = None  # fresh enough to bet on, refreshed or not
        elif problem is None:
            problem = PROPS_NONE
        fetched_at = min((q.fetched_at for q in quotes), default=None)
        return PropBoard(game.game_id, tuple(quotes), fetched_at, problem)

    async def refresh_props(self, game: NHLGame, now: datetime) -> str | None:
        """Fetch the game's props unless they are fresh or a call isn't
        allowed. None when they are fresh now, else why not (member-facing)."""
        source = self.props_source
        if source is None or not self.props_offered():
            return PROPS_OFF
        if game.start <= now:
            return PROPS_STARTED
        hours = self.config.props_hours_before
        if game.start - now > timedelta(hours=hours):
            return PROPS_NOT_YET.format(hours=hours)
        async with self.lock:
            if self.problem(source, now) is not None:
                return PROPS_UNAVAILABLE
            event = await self.props_event(source, game, now)
            if event is None:
                return PROPS_NOT_LISTED
            if await self.props_fresh(source, event.event_id, now):
                if await self.prop_quotes(now, game.game_id):
                    return None  # fetched within bet_max_age_minutes (maybe by another request)
                if await self.props_paid(source, event.event_id, now):
                    return PROPS_NONE  # bought lately, nothing usable: not again until stale
            last = await cache.newest_fetch(
                self.odds_db,
                ok_only=False,
                provider=source.name,
                kind=PROPS,
                event_id=event.event_id,
            )
            if last is not None and now - last < self.min_gap:
                return PROPS_NONE  # asked moments ago, with nothing (fresh) to show
            if (why := await self.props_budget_refusal(source, now)) is not None:
                return why
            players = await self.game_players(game, now)
            if players is None:
                return PROPS_ROSTERS
            fetched = await self.call_props(source, event, players, now)
            if fetched is None:
                return PROPS_UNAVAILABLE
            return None if fetched.props else PROPS_NONE

    async def props_fresh(self, source: PropsSource, event_id: str, now: datetime) -> bool:
        """Whether the event's props were fetched in the last bet_max_age_minutes
        (an answer without props too: an empty one costs nothing, so it may be
        asked again after min_refresh_minutes)."""
        newest = await cache.newest_fetch(
            self.odds_db, provider=source.name, kind=PROPS, event_id=event_id
        )
        return newest is not None and now - newest <= self.max_age

    async def props_paid(self, source: PropsSource, event_id: str, now: datetime) -> bool:
        """Whether the event's props calls of the last bet_max_age_minutes cost
        credits (an answer with none usable is then not bought again)."""
        spent = await cache.credits_used(
            self.odds_db, now - self.max_age, provider=source.name, kind=PROPS, event_id=event_id
        )
        return spent > 0

    async def props_event(self, source: PropsSource, game: NHLGame, now: datetime) -> Event | None:
        """The source's event of the game: cached, else looked up in its free
        event list (at most every min_refresh_minutes; again once the cached
        one was last listed EVENT_LIST_TTL ago, in case it was relisted)."""
        found = await cache.provider_event(self.odds_db, source.name, game.game_id)
        cached = found[0] if found is not None else None
        if found is not None and now - found[1] < EVENT_LIST_TTL:
            return cached
        asked = await cache.newest_fetch(
            self.odds_db, ok_only=False, provider=source.name, kind=EVENTS
        )
        if asked is not None and now - asked < self.min_gap:
            return cached
        try:
            fetched = await source.events(await self.nhl_games(now))
        except FetchError as exc:
            await self.failed(exc, now, markets=(), kind=EVENTS)
            return cached
        except Exception as exc:  # a bug or a response nobody foresaw
            log.exception("odds: %s event list failed unexpectedly", source.name)
            await self.failed(unforeseen_error(source.name, exc), now, markets=(), kind=EVENTS)
            return cached
        await cache.save_fetch(
            self.odds_db,
            source.name,
            at=now,
            endpoint=fetched.endpoint,
            markets=(),
            usage=fetched.usage,
            events=fetched.events,
            kind=EVENTS,
        )
        found = await cache.provider_event(self.odds_db, source.name, game.game_id)
        return found[0] if found is not None else None

    async def props_spending(self, source: PropsSource, now: datetime) -> tuple[int, int, int]:
        """(credits props spent in the last 24 hours, the most they may, the
        month's credits left)."""
        cfg = self.config
        _, left = await self.credits(source, now)
        spent = await cache.credits_used(self.odds_db, now - DAY, provider=source.name, kind=PROPS)
        allowed = schedule.props_allowance(
            cfg.props_credits_per_day, left, cfg.reserve, schedule.days_left(now)
        )
        return spent, allowed, left

    async def props_budget_refusal(self, source: PropsSource, now: datetime) -> str | None:
        """Why a props call (at its worst cost) isn't affordable now, or None."""
        cost = source.props_cost(self.config.prop_markets)
        spent, allowed, left = await self.props_spending(source, now)
        if not schedule.budget_allows(left, cost, self.config.reserve, on_demand=False):
            return MONTH_SPENT  # props never touch the reserve
        if spent + cost > allowed:
            return PROPS_DAY_SPENT
        return None

    async def game_players(self, game: NHLGame, now: datetime) -> list[Player] | None:
        """Both teams' NHL rosters (kept ROSTER_TTL), or None when one can't
        be read: props aren't fetched for players that can't be matched."""
        if self.rosters is None:
            return None
        players: list[Player] = []
        for team in (game.away, game.home):
            cached = self.roster_cache.get(team)
            if cached is None or now - cached[0] >= ROSTER_TTL:
                try:
                    roster = parse_roster(await self.rosters(team), team)
                except (httpx.HTTPError, AttributeError, TypeError) as exc:
                    log.warning("odds: no %s roster for player props: %r", team, exc)
                    return None
                if not roster:
                    log.warning("odds: the %s roster has no players", team)
                    return None
                cached = self.roster_cache[team] = (now, roster)
            players += cached[1]
        return players

    async def call_props(
        self, source: PropsSource, event: Event, players: Sequence[Player], now: datetime
    ) -> Fetched | None:
        """One props call, recorded in the ledger whatever happens (counted at
        its worst cost when the provider didn't say); None if it failed."""
        markets = self.config.prop_markets
        bets = tuple(dict.fromkeys(PROP_API_MARKETS[m] for m in markets))  # as the ledger says
        try:
            fetched = await source.props(event, markets, players)
        except FetchError as exc:
            await self.failed(exc, now, markets=bets, kind=PROPS, event_id=event.event_id)
            if exc.status.startswith("HTTP 404"):  # gone (relisted?): look its game up again
                await cache.forget_event(self.odds_db, source.name, event.event_id)
            return None
        except Exception as exc:  # a bug or a response nobody foresaw: still counted
            log.exception("odds: %s props failed unexpectedly", source.name)
            failure = unforeseen_error(source.name, exc, Usage(cost=source.props_cost(markets)))
            await self.failed(failure, now, markets=bets, kind=PROPS, event_id=event.event_id)
            return None
        await cache.save_fetch(
            self.odds_db,
            fetched.provider,
            at=now,
            endpoint=fetched.endpoint,
            markets=fetched.markets,
            usage=fetched.usage,
            events=fetched.events,
            props=fetched.props,
            kind=PROPS,
            event_id=event.event_id,
        )
        log.info(
            "odds: %s props of %s @ %s: %d prices, %s credits",
            source.name,
            event.away,
            event.home,
            len(fetched.props),
            fetched.usage.cost,
        )
        return fetched

    async def props_status(self, now: datetime) -> str:
        """How player props stand, for moderators."""
        source = self.props_source
        if source is None:
            return "off ([odds] prop_markets is empty)"
        if (problem := self.problem(source, now)) is not None:
            return f"unavailable: {problem}"
        cost = source.props_cost(self.config.prop_markets)
        spent, allowed, _ = await self.props_spending(source, now)
        return (
            f"{spent} credits in the last 24 h, {allowed} allowed "
            f"(up to {cost} a game, {self.config.props_hours_before} h before puck drop, "
            "on request)"
        )

    # ---- status -----------------------------------------------------------

    async def next_call(self, now: datetime) -> datetime | None:
        starts = [g.start for g in await self.nhl_games(now)]  # the whole game day's
        provider, cfg = self.primary, self.config
        last = await self.last_call(provider)
        if provider.metered:
            targets = schedule.refresh_targets(
                starts, cfg.refresh_minutes_before_first, cfg.refresh_minutes_before_wave
            )
            return schedule.next_metered(targets, last, now, self.min_gap)
        windows = schedule.free_windows(starts, cfg.refresh_minutes_before_first)
        return schedule.next_free(windows, last, now, self.min_gap)

    async def status(self, now: datetime | None = None) -> OddsStatus:
        now = now or datetime.now(UTC)
        last = await cache.latest_status(self.odds_db, self.primary.name)
        candidates: list[Provider | PropsSource] = [*self.sources()]
        if self.props_source is not None:
            candidates.append(self.props_source)
        metered = next((p for p in candidates if p.metered), None)
        used, left = await self.credits(metered, now) if metered else (0, 0)
        problem = self.problem(self.primary, now)
        return OddsStatus(
            provider=self.primary.name,
            fallback=self.fallback.name if self.fallback else None,
            problem=problem,
            last_call=last[0] if last else None,
            last_result=last[1] if last else None,
            last_ok=await cache.newest_fetch(self.odds_db),
            next_call=await self.next_call(now) if problem is None else None,
            metered=metered.name if metered else None,
            credits_used=used,
            credits_left=left,
            credits_limit=self.config.requests_per_month,
            reserve=self.config.reserve,
            props=await self.props_status(now),
        )
