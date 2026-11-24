"""Async client for the public NHL web API (https://api-web.nhle.com/v1)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date
from typing import Any

import httpx

from vezina.nhl.models import (
    PlayByPlay,
    ScheduledGame,
    StandingRow,
    parse_schedule,
    parse_standings,
)

log = logging.getLogger(__name__)

BASE_URL = "https://api-web.nhle.com/v1"
PBP_CACHE_SECONDS = 4.0  # under the 5 s live poll, so live posts stay current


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

    async def close(self) -> None:
        await self.http.aclose()

    async def get_json(self, path: str) -> dict[str, Any]:
        """GET a path, retrying transport errors and 5xx with linear backoff."""
        for attempt in range(self.retries + 1):
            try:
                resp = await self.http.get(path)
                if resp.status_code < 500:
                    resp.raise_for_status()
                    return resp.json()
                log.warning("NHL API %s -> %s", path, resp.status_code)
            except httpx.TransportError as exc:
                log.warning("NHL API %s failed: %s", path, exc)
            if attempt < self.retries:
                await asyncio.sleep(self.backoff * (attempt + 1))
        raise httpx.HTTPError(f"NHL API {path} failed after {self.retries + 1} attempts")

    async def schedule(self, day: date | None = None) -> list[ScheduledGame]:
        path = f"/schedule/{day.isoformat()}" if day else "/schedule/now"
        return parse_schedule(await self.get_json(path))

    async def standings(self, day: date | None = None) -> list[StandingRow]:
        """Current standings, or the standings as of `day`."""
        path = f"/standings/{day.isoformat()}" if day else "/standings/now"
        return parse_standings(await self.get_json(path))

    async def landing(self, game_id: int) -> dict[str, Any]:
        """Raw gamecenter landing (pre-game matchup, leaders, goalie comparison)."""
        return await self.get_json(f"/gamecenter/{game_id}/landing")

    async def club_schedule(self, abbrev: str) -> list[ScheduledGame]:
        """One team's games for the current season."""
        data = await self.get_json(f"/club-schedule-season/{abbrev}/now")
        return [ScheduledGame.from_api(g) for g in data.get("games", [])]

    async def club_stats(self, abbrev: str) -> dict[str, Any]:
        """Raw current-season skater and goalie stats for one team."""
        return await self.get_json(f"/club-stats/{abbrev}/now")

    async def boxscore(self, game_id: int) -> dict[str, Any]:
        """Raw gamecenter boxscore (per-player game stats, incl. goalies)."""
        return await self.get_json(f"/gamecenter/{game_id}/boxscore")

    async def play_by_play(self, game_id: int) -> PlayByPlay:
        cached = self._pbp.get(game_id)
        if cached is not None and time.monotonic() - cached[0] < PBP_CACHE_SECONDS:
            return cached[1]
        pbp = PlayByPlay.from_api(await self.get_json(f"/gamecenter/{game_id}/play-by-play"))
        self._pbp = {g: v for g, v in self._pbp.items() if time.monotonic() - v[0] < 60}
        self._pbp[game_id] = (time.monotonic(), pbp)
        return pbp
