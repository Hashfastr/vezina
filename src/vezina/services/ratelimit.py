"""Pace Discord requests after a 429 by its Retry-After.

discord.py sleeps a 429's retry_after and retries the request, but it only
learns a route's limit from the headers of successful responses. Discord's
hidden sub-limits (editing many messages with attachments in one channel, for
example) still report requests remaining, so after the retry succeeds the next
request goes straight out and is rate limited again. Every 429 counts toward
Discord's invalid-request limit, which ends in a temporary Cloudflare ban.

RetryAfterPacer hooks aiohttp's request tracing (discord.Client's `http_trace`).
A 429 holds its route until the Retry-After has passed and spaces that route's
later requests by the window the 429 revealed (the gap since the previous
request plus the Retry-After). A global 429 holds every route. A route left idle
for `idle_forget` seconds goes back to unpaced. Interaction responses are never
held: Discord drops them after 3 seconds.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

# A snowflake path segment that isn't a major parameter (the channel, guild or
# webhook a limit belongs to), e.g. the message id in /channels/1/messages/2.
MINOR_ID = re.compile(r"(?<!/channels)(?<!/guilds)(?<!/webhooks)/\d+(?=/|$)")
API_PATH = re.compile(r"^/api(?:/v\d+)?")
# a webhook's token is a credential (anyone holding it can post as the webhook):
# keep it out of route keys, which are logged, but keep routes apart by a short
# digest of it. Interaction followups all share the application's webhook id, and
# Discord limits them per token: one member's 429 must not pace everyone else's.
WEBHOOK_TOKEN = re.compile(r"^(/webhooks/\d+)/([^/]+)")
MAX_ROUTES = 2048  # prune idle routes beyond this many


def _mask_token(match: re.Match[str]) -> str:
    digest = hashlib.sha256(match[2].encode()).hexdigest()[:12]
    return f"{match[1]}/{{token:{digest}}}"


def route_key(method: str, host: str | None, path: str) -> str | None:
    """`method` plus `path` with minor ids dropped, for Discord API requests other
    than interaction responses; None for anything that must not be paced."""
    if not (host == "discord.com" or (host or "").endswith(".discord.com")):
        return None
    path = API_PATH.sub("", path)
    if not path or path.startswith("/interactions/"):
        return None
    path = WEBHOOK_TOKEN.sub(_mask_token, path)
    return f"{method.upper()} {MINOR_ID.sub('/{id}', path)}"


def retry_after(headers: Mapping[str, str]) -> float | None:
    """Seconds a 429 asks to wait: the larger of Retry-After and
    X-RateLimit-Reset-After (Retry-After is whole seconds, rounded up)."""
    values = []
    for name in ("Retry-After", "X-RateLimit-Reset-After"):
        try:
            values.append(float(headers[name]))
        except (KeyError, TypeError, ValueError):
            continue
    return max(values) if values else None


@dataclass
class _Route:
    last_start: float
    prev_start: float | None = None
    interval: float = 0.0  # learned minimum spacing between requests
    next_at: float = 0.0  # earliest start of the next request


class RetryAfterPacer:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        max_interval: float = 60.0,
        idle_forget: float = 900.0,
    ) -> None:
        self.clock, self.sleep = clock, sleep
        self.max_interval, self.idle_forget = max_interval, idle_forget
        self.routes: dict[str, _Route] = {}
        self.global_until = 0.0

    def reserve(self, key: str) -> float:
        """Book the next start on `key`; returns how long to wait for it."""
        now = self.clock()
        route = self.routes.get(key)
        if route is not None and now - route.last_start > self.idle_forget:
            route = None  # idle long enough: the limit has long reset
        if route is None:
            if len(self.routes) >= MAX_ROUTES:
                self._prune(now)
            route = self.routes[key] = _Route(last_start=now)
            start = max(now, self.global_until)
        else:
            start = max(now, route.next_at, self.global_until)
            route.prev_start, route.last_start = route.last_start, start
        route.next_at = start + route.interval
        return start - now

    def rate_limited(self, key: str, seconds: float, is_global: bool = False) -> None:
        """A request on `key` got a 429 asking to wait `seconds`."""
        now = self.clock()
        if is_global:
            self.global_until = max(self.global_until, now + seconds)
        route = self.routes.setdefault(key, _Route(last_start=now))
        gap = route.last_start - route.prev_start if route.prev_start is not None else 0.0
        route.interval = min(self.max_interval, max(route.interval, gap + seconds))
        route.next_at = max(route.next_at, now + seconds)

    def _prune(self, now: float) -> None:
        for key in [k for k, r in self.routes.items() if now - r.last_start > self.idle_forget]:
            del self.routes[key]

    async def on_request_start(self, _session: Any, _ctx: Any, params: Any) -> None:
        key = route_key(params.method, params.url.host, params.url.path)
        if key is None:
            return
        if (wait := self.reserve(key)) > 0:
            log.debug("pacing %s: waiting %.2fs (Retry-After)", key, wait)
            await self.sleep(wait)

    async def on_request_end(self, _session: Any, _ctx: Any, params: Any) -> None:
        if params.response.status != 429:
            return
        key = route_key(params.method, params.url.host, params.url.path)
        seconds = retry_after(params.response.headers)
        if key is None or seconds is None:
            return
        is_global = params.response.headers.get("X-RateLimit-Global", "").lower() == "true"
        self.rate_limited(key, seconds, is_global)
        log.info(
            "429 on %s (Retry-After %.2fs): pacing to one request per %.2fs",
            key,
            seconds,
            self.routes[key].interval,
        )

    def trace_config(self) -> aiohttp.TraceConfig:
        config = aiohttp.TraceConfig()
        config.on_request_start.append(self.on_request_start)
        config.on_request_end.append(self.on_request_end)
        return config
