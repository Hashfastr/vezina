"""Async client for the public NHL web API (https://api-web.nhle.com/v1)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar

import httpx

from vezina.nhl.models import (
    PlayByPlay,
    ScheduledGame,
    StandingRow,
    parse_games,
    parse_schedule,
    parse_standings,
)

log = logging.getLogger(__name__)

BASE_URL = "https://api-web.nhle.com/v1"
SHIFT_CHARTS_URL = "https://api.nhle.com/stats/rest/en/shiftcharts"  # the stats API's host
PBP_CACHE_SECONDS = 4.0  # under the 5 s live poll, so live posts stay current
# How long parsed responses are reused (seconds, from the request's start).
STANDINGS_TTL = 60.0
PAST_STANDINGS_TTL = 24 * 3600.0  # standings as of a past day never change
SCHEDULE_TTL = 60.0
CLUB_SCHEDULE_TTL = 300.0
LANDING_TTL = 60.0  # landing(cached=True): /tv and !tv
HEADSHOT_HOST = "assets.nhle.com"  # player photos (landing threeStars.headshot)
HEADSHOT_MAX_BYTES = 2_000_000
HEADSHOTS_KEPT = 64  # photos kept in memory (a few games' stars)
T = TypeVar("T")


class NHLClient:
    def __init__(
        self,
        http: httpx.AsyncClient | None = None,
        retries: int = 2,
        backoff: float = 1.0,
    ) -> None:
        self.http = http or httpx.AsyncClient(
            base_url=BASE_URL, timeout=10.0, follow_redirects=True
        )
        self.retries = retries
        self.backoff = backoff
        # game_id -> (fetched at, play-by-play): /period and the live loop share it,
        # so members spamming /period can't multiply calls to the NHL API
        self._pbp: dict[int, tuple[float, PlayByPlay]] = {}
        # path -> (expires at, request): the standings/schedule loops, /refresh and
        # the slash commands share one request per path while it is fresh
        self._cache: dict[str, tuple[float, asyncio.Future[Any]]] = {}
        self._headshots: dict[str, bytes] = {}  # url -> photo, oldest first

    async def close(self) -> None:
        await self.http.aclose()

    async def get_json(self, path: str, retries: int | None = None) -> dict[str, Any]:
        """GET a path (or an absolute URL, such as another NHL API host's),
        retrying transport errors and 5xx with linear backoff
        (`retries` times, default the client's). Errors are logged by repr: a
        timeout's str() is empty."""
        retries = self.retries if retries is None else retries
        problem = ""
        for attempt in range(retries + 1):
            try:
                resp = await self.http.get(path)
                if resp.status_code < 500:
                    resp.raise_for_status()
                    data = resp.json()
                    if isinstance(data, dict):
                        return data
                    problem = "not a JSON object"
                else:
                    problem = f"HTTP {resp.status_code}"
            except httpx.TransportError as exc:
                problem = repr(exc)
            except ValueError as exc:  # a 200 that isn't JSON (a CDN error page)
                problem = f"bad JSON: {exc!r}"
            log.warning("NHL API %s failed: %s", path, problem)
            if attempt < retries:
                await asyncio.sleep(self.backoff * (attempt + 1))
        raise httpx.HTTPError(f"NHL API {path} failed after {retries + 1} attempts: {problem}")

    async def _cached(
        self, path: str, ttl: float, parse: Callable[[dict[str, Any]], Sequence[T]]
    ) -> list[T]:
        """GET and parse `path`, reusing the parsed result for `ttl` seconds.
        Concurrent callers share one in-flight request; a failed request is not
        cached. Each caller gets its own list of the (frozen) parsed items."""
        now = time.monotonic()
        entry = self._cache.get(path)
        if entry is None or (entry[1].done() and now >= entry[0]):
            self._cache = {p: e for p, e in self._cache.items() if not e[1].done() or now < e[0]}
            future = asyncio.ensure_future(self._load(path, parse))
            # an error nobody awaits any more (all callers cancelled) is not logged as lost
            future.add_done_callback(lambda f: f.cancelled() or f.exception())
            entry = self._cache[path] = (now + ttl, future)
        # shielded: one caller giving up doesn't cancel the request the others wait on
        return list(await asyncio.shield(entry[1]))

    async def _load(
        self, path: str, parse: Callable[[dict[str, Any]], Sequence[T]]
    ) -> tuple[T, ...]:
        try:
            return tuple(parse(await self.get_json(path)))
        except BaseException:
            entry = self._cache.get(path)
            if entry is not None and entry[1] is asyncio.current_task():
                del self._cache[path]  # don't cache failures
            raise

    async def schedule(self, day: date | None = None) -> list[ScheduledGame]:
        path = f"/schedule/{day.isoformat()}" if day else "/schedule/now"
        return await self._cached(path, SCHEDULE_TTL, parse_schedule)

    async def standings(self, day: date | None = None) -> list[StandingRow]:
        """Current standings, or the standings as of `day`."""
        if day is None:
            return await self._cached("/standings/now", STANDINGS_TTL, parse_standings)
        # "past" leaves a day's margin: the NHL's today may be behind UTC's
        past = day < datetime.now(UTC).date() - timedelta(days=1)
        ttl = PAST_STANDINGS_TTL if past else STANDINGS_TTL
        return await self._cached(f"/standings/{day.isoformat()}", ttl, parse_standings)

    async def landing(self, game_id: int, *, cached: bool = False) -> dict[str, Any]:
        """Raw gamecenter landing (pre-game matchup, leaders, goalie comparison).
        `cached`: reuse one response for LANDING_TTL (members' /tv and !tv, which
        only read it); settlement, the brief and the three stars fetch it fresh."""
        path = f"/gamecenter/{game_id}/landing"
        if not cached:
            return await self.get_json(path)
        return (await self._cached(path, LANDING_TTL, lambda data: (data,)))[0]

    async def club_schedule(self, abbrev: str) -> list[ScheduledGame]:
        """One team's games for the current season."""
        return await self._cached(
            f"/club-schedule-season/{abbrev}/now", CLUB_SCHEDULE_TTL, _parse_club_schedule
        )

    async def club_stats(self, abbrev: str) -> dict[str, Any]:
        """Raw current-season skater and goalie stats for one team."""
        return await self.get_json(f"/club-stats/{abbrev}/now")

    async def roster(self, abbrev: str) -> dict[str, Any]:
        """Raw current roster of one team (forwards, defensemen, goalies)."""
        return await self.get_json(f"/roster/{abbrev}/current")

    async def boxscore(self, game_id: int) -> dict[str, Any]:
        """Raw gamecenter boxscore (per-player game stats, incl. goalies)."""
        return await self.get_json(f"/gamecenter/{game_id}/boxscore")

    async def shift_charts(self, game_id: int) -> dict[str, Any]:
        """Raw shift chart: a row per player shift (and per goal); read it with
        nhl.toi.parse_shifts. Uncached."""
        return await self.get_json(f"{SHIFT_CHARTS_URL}?cayenneExp=gameId={game_id}")

    async def headshot(self, url: str) -> bytes | None:
        """A player's photo (a three stars' `headshot` URL), or None: not an
        https URL on HEADSHOT_HOST, too big, or the fetch failed (logged).
        Kept in memory (HEADSHOTS_KEPT), one try, no retry: a card without
        the photo still posts."""
        if url in self._headshots:
            return self._headshots[url]
        parsed = httpx.URL(url) if url else None
        if parsed is None or parsed.scheme != "https" or parsed.host != HEADSHOT_HOST:
            return None
        try:
            resp = await self.http.get(url)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("headshot %s failed: %r", url, exc)
            return None
        if resp.url.host != HEADSHOT_HOST:  # redirected elsewhere
            log.warning("headshot %s redirected to %s", url, resp.url.host)
            return None
        if len(resp.content) > HEADSHOT_MAX_BYTES:
            log.warning("headshot %s too big (%d bytes)", url, len(resp.content))
            return None
        self._headshots[url] = resp.content
        while len(self._headshots) > HEADSHOTS_KEPT:
            del self._headshots[next(iter(self._headshots))]
        return resp.content

    async def play_by_play(self, game_id: int, retries: int | None = None) -> PlayByPlay:
        """The game's play-by-play (cached PBP_CACHE_SECONDS). The live loop passes
        retries=0: its next poll, seconds later, is the retry."""
        cached = self._pbp.get(game_id)
        if cached is not None and time.monotonic() - cached[0] < PBP_CACHE_SECONDS:
            return cached[1]
        path = f"/gamecenter/{game_id}/play-by-play"
        pbp = PlayByPlay.from_api(await self.get_json(path, retries))
        self._pbp = {g: v for g, v in self._pbp.items() if time.monotonic() - v[0] < 60}
        self._pbp[game_id] = (time.monotonic(), pbp)
        return pbp


def _parse_club_schedule(data: dict[str, Any]) -> list[ScheduledGame]:
    return parse_games(data.get("games"))
