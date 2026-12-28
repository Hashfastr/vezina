"""Rate limits of the bet page's link paths (pure, in memory): a token bucket
per key, `RateLimit`.

The API (vezina.web.api) keeps two: per link (its hash, once found) and per
client IP (only the /<token> requests that find no live link). Behind the
reverse proxy every request comes from the proxy's address (X-Forwarded-For is
not trusted), so the per-IP limit is one shared ceiling: charged to live links
too, any internet scanner's stray paths would lock every member out.
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_KEYS = 10_000  # beyond this many keys, those whose bucket is full again are dropped


@dataclass
class Bucket:
    tokens: float
    at: float  # when `tokens` was counted (monotonic seconds)


class RateLimit:
    """`burst` requests at once per key, refilled at `per_second`."""

    def __init__(self, burst: int, per_second: float) -> None:
        self.burst = burst
        self.per_second = per_second
        self._buckets: dict[str, Bucket] = {}

    def _tokens(self, bucket: Bucket, now: float) -> float:
        return min(self.burst, bucket.tokens + (now - bucket.at) * self.per_second)

    def wait(self, key: str, now: float) -> float | None:
        """None when `key` may make a request at `now` (monotonic seconds; it is
        counted), else the seconds until it may."""
        bucket = self._buckets.get(key)
        tokens = self.burst if bucket is None else self._tokens(bucket, now)
        if tokens < 1:
            return (1 - tokens) / self.per_second
        if bucket is None and len(self._buckets) >= MAX_KEYS:
            self._prune(now)
        self._buckets[key] = Bucket(tokens - 1, now)
        return None

    def _prune(self, now: float) -> None:
        """Forget the keys whose bucket is full again: they are as if new."""
        self._buckets = {
            key: bucket
            for key, bucket in self._buckets.items()
            if self._tokens(bucket, now) < self.burst
        }
