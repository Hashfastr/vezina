"""Fetch contracts from CapWages' JSON API (see vezina.contracts.capwages).

Responses are cached for CACHE_SECONDS (contracts change a few times a year;
CapWages itself caches for 5 minutes), and the slug found for each NHL id is
remembered, so asking twice about a player costs at most one request. At most
CONCURRENT_REQUESTS requests are in flight at once, whoever asks (/contract is
also paced per member: services.cooldowns).
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from vezina.contracts.capwages import (
    SITE,
    PlayerContracts,
    parse_player,
    slug_bases,
    slugify,
    suffixed,
)
from vezina.contracts.players import Player, first_names, last_names

log = logging.getLogger(__name__)
CACHE_SECONDS = 3600.0
CACHE_MAX = 500
TIMEOUT_SECONDS = 10.0
MAX_REQUESTS = 8  # per lookup: name variants x same-name suffixes
CONCURRENT_REQUESTS = 2  # across every lookup
USER_AGENT = "Vezina (Discord bot for an NHL fan server)"


class CapWagesClient:
    def __init__(self, http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(
            base_url=SITE,
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        self._cache: dict[str, tuple[float, PlayerContracts | None]] = {}
        self._slugs: dict[int, str] = {}  # nhl id -> slug found for it
        self._requests = asyncio.Semaphore(CONCURRENT_REQUESTS)

    async def close(self) -> None:
        await self.http.aclose()

    async def player(self, slug: str) -> PlayerContracts | None:
        """The player at `slug`; None if CapWages has none. Raises
        httpx.HTTPError when CapWages can't be reached or answers oddly."""
        now = time.monotonic()
        cached = self._cache.get(slug)
        if cached is not None and now < cached[0]:
            return cached[1]
        async with self._requests:
            resp = await self.http.get(f"/api/players/{slug}")
        if resp.status_code == 404:
            found = None
        else:
            resp.raise_for_status()
            try:
                found = parse_player(resp.json())
            except ValueError as exc:  # a 200 that isn't JSON (a challenge page)
                raise httpx.HTTPError(f"CapWages {slug}: not JSON") from exc
        if len(self._cache) >= CACHE_MAX:
            self._cache = {s: e for s, e in self._cache.items() if now < e[0]}
            while len(self._cache) >= CACHE_MAX:
                self._cache.pop(next(iter(self._cache)))
        self._cache[slug] = (now + CACHE_SECONDS, found)
        return found

    async def find(self, player: Player) -> PlayerContracts | None:
        """`player`'s CapWages record, matched on the NHL id: tries the name (and
        its other spellings), then the "-1", "-2" slugs of namesakes."""
        slug = self._slugs.get(player.nhl_id)
        found = await self.player(slug) if slug else None
        if found is not None and found.nhl_id == player.nhl_id:
            return found
        requests = 0
        bases = [
            base
            for last in last_names(player.last)
            for base in slug_bases(first_names(player.first), last)
        ]
        for base in dict.fromkeys(bases):
            for slug in suffixed(base):
                if requests >= MAX_REQUESTS:
                    return None
                requests += 1
                found = await self.player(slug)
                if found is None:  # namesakes are numbered after it, without gaps
                    break
                if found.nhl_id == player.nhl_id:
                    self._slugs[player.nhl_id] = slug
                    return found
        return None

    async def guess(self, text: str) -> PlayerContracts | None:
        """The CapWages player whose slug is `text` itself: for someone not on
        an NHL roster (a prospect, a player in the minors)."""
        slug = slugify(text)
        return await self.player(slug) if slug else None
