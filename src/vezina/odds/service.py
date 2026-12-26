"""Keeping the odds cache filled: scheduled and on-demand refreshes, within budget.

`OddsService` owns the configured providers ([odds] provider and fallback,
vezina.odds.providers) and calls them:

- `scheduled_refresh(now)`: the parlays cog's loop, every few minutes; calls
  a source only when vezina.odds.schedule says a refresh is due (game days
  only) and, for a metered source, the month's budget less the reserve allows.
- `fresh_quotes(now)`: for /parlay odds and place (vezina-dp1.7): when the
  newest prices are older than [parlays] bet_max_age_minutes, refresh first
  if allowed (the reserve may be used; a metered source only when a game
  starts within ON_DEMAND_METERED), then return the cached prices no older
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
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from vezina.config import Config, OddsConfig
from vezina.db import Database
from vezina.games import store as games_store
from vezina.games.lifecycle import State
from vezina.odds import cache, schedule
from vezina.odds.cache import Quote, Usage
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
from vezina.odds.the_odds_api import TheOddsAPI

log = logging.getLogger(__name__)

LOOKAHEAD = timedelta(days=8)  # NHL games to match events against (the schedule is weekly)
KEEP_EVENTS = timedelta(days=1)  # cached events are pruned this long after their start
UNAVAILABLE = "Odds are unavailable right now."
NO_PRICES = "The odds source has no prices right now; try again later."
# a metered source is called on demand only when a game starts this soon (owner
# decision, 2026-12-25): off days and breaks spend no credits on requests
ON_DEMAND_METERED = timedelta(hours=24)
NO_GAME_SOON = "No game starts within a day; the odds are refreshed on game days."


def make_providers(config: OddsConfig) -> dict[str, Provider]:
    """Every provider the config names, by name."""
    made: dict[str, Provider] = {}
    for name in {config.provider, config.fallback} - {""}:
        if name == NHL_FEED:
            made[name] = NHLPartnerFeed(country=config.nhl_country)
        elif name == THE_ODDS_API:
            made[name] = TheOddsAPI(api_key=config.api_key, bookmakers=config.bookmakers)
    return made


def _month_end(now: datetime) -> datetime:
    """The start of the next UTC month."""
    now = now.astimezone(UTC)
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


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
    """What /parlay odds and place work from."""

    quotes: tuple[Quote, ...]  # fresh, of games not started, one fetch per game and market
    # when the oldest of those prices was fetched (no prices: the newest
    # successful call; None: never)
    fetched_at: datetime | None
    refreshed: bool  # this request fetched new prices
    problem: str | None  # member-facing: why they weren't refreshed, when they're stale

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
    return lines


class OddsService:
    def __init__(
        self,
        config: Config,
        db: Database,
        odds_db: Database,
        providers: Mapping[str, Provider] | None = None,
    ) -> None:
        self.config = config.odds
        self.max_age = timedelta(minutes=config.parlays.bet_max_age_minutes)
        self.min_gap = timedelta(minutes=config.odds.min_refresh_minutes)
        self.db = db
        self.odds_db = odds_db
        self.providers = dict(providers) if providers is not None else make_providers(config.odds)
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

    def sources(self) -> list[Provider]:
        return [p for p in (self.primary, self.fallback) if p is not None]

    def problem(self, provider: Provider, now: datetime) -> str | None:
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

    async def credits(self, provider: Provider, now: datetime) -> tuple[int, int]:
        """(used, left) of a metered source this month."""
        used = await cache.used_this_month(self.odds_db, now, provider=provider.name)
        reported = await cache.latest_usage(
            self.odds_db, provider=provider.name, since=cache.month_start(now)
        )
        left = schedule.credits_left(self.config.requests_per_month, used, reported)
        return self.config.requests_per_month - left, left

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
            return "The odds were checked moments ago."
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
        if provider.metered:
            _, left = await self.credits(provider, now)
            if not schedule.budget_allows(
                left, provider.cost, self.config.reserve, on_demand=on_demand
            ):
                return "This month's odds budget is spent."
        return None

    # ---- calling ----------------------------------------------------------

    async def call(
        self, provider: Provider, games: Sequence[NHLGame], now: datetime
    ) -> Fetched | None:
        """One call, recorded in the ledger whatever happens; None if it failed."""
        try:
            fetched = await provider.fetch(games)
        except FetchError as exc:
            await cache.save_fetch(
                self.odds_db,
                provider.name,
                at=now,
                endpoint=exc.endpoint,
                markets=MARKETS,
                usage=exc.usage,
                status=exc.status,
            )
            if exc.retry_after is not None:
                until = now + exc.retry_after
                self.halted[provider.name] = (exc.status, until)
                log.warning(
                    "odds: %s rate-limited (%s); no calls until %s",
                    provider.name,
                    exc.status,
                    until,
                )
            elif exc.halt:
                # a bad key waits for a restart (with the fixed key); a spent
                # quota for the next month
                quota = "401" not in exc.status or "quota" in exc.status.lower()
                until = _month_end(now) if quota else None
                self.halted[provider.name] = (exc.status, until)
                log.error(
                    "odds: %s refused (%s); no more calls until %s",
                    provider.name,
                    exc.status,
                    until or "a restart",
                )
            else:
                log.warning("odds: %s failed: %s", provider.name, exc.status)
            return None
        except Exception as exc:  # a bug or a response nobody foresaw: still counted
            log.exception("odds: %s failed unexpectedly", provider.name)
            await cache.save_fetch(
                self.odds_db,
                provider.name,
                at=now,
                endpoint="?",
                markets=MARKETS,
                usage=Usage(cost=provider.cost),
                status=f"error: {exc!r}"[:200],
            )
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
                if await self.call_priced(self.primary, games, now):
                    return None
                why = NO_PRICES
            elif self.problem(self.primary, now) is None:
                return why  # not due, or asked moments ago: the fallback waits too
            fallback = self.fallback
            if (
                fallback is not None
                and await self.refusal(fallback, starts, now, on_demand=on_demand) is None
                and await self.call_priced(fallback, games, now)
            ):
                return None
            return why

    async def call_priced(
        self, provider: Provider, games: Sequence[NHLGame], now: datetime
    ) -> bool:
        """`call`, and whether it priced an upcoming game."""
        fetched = await self.call(provider, games, now)
        return fetched is not None and self.priced(fetched, now)

    async def is_fresh(self, now: datetime) -> bool:
        newest = await cache.newest_fetch(self.odds_db)
        return newest is not None and now - newest <= self.max_age

    async def scheduled_refresh(self, now: datetime | None = None) -> str | None:
        """The loop's tick: a refresh when one is due (see `refresh`)."""
        return await self.refresh(now or datetime.now(UTC), on_demand=False)

    async def quotes(self, now: datetime) -> list[Quote]:
        """The cached prices of games not started, at most bet_max_age_minutes
        old (see best_quotes)."""
        quotes = await cache.upcoming_quotes(self.odds_db, now)
        return best_quotes(quotes, self.primary.name, fresh_since=now - self.max_age)

    async def fresh_quotes(self, now: datetime | None = None) -> OddsBoard:
        """The cached prices of games not started, refreshed first when older
        than bet_max_age_minutes and a call is allowed."""
        now = now or datetime.now(UTC)
        problem: str | None = None
        refreshed = False
        if not await self.is_fresh(now):
            problem = await self.refresh(now, on_demand=True)
            refreshed = problem is None
        if await self.is_fresh(now):
            problem = None
        quotes = await self.quotes(now)
        if quotes:
            fetched_at: datetime | None = min(q.fetched_at for q in quotes)
        else:
            fetched_at = await cache.newest_fetch(self.odds_db)
        return OddsBoard(tuple(quotes), fetched_at, refreshed, problem)

    async def prune(self, now: datetime) -> int:
        return await cache.prune(self.odds_db, now - KEEP_EVENTS)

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
        metered = next((p for p in self.sources() if p.metered), None)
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
        )
