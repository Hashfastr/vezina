"""Per-key asyncio locks (one per user, say) that last only while in use.

Each table is its own instance, so the same key in two tables is two locks
(the documented order "exile before onboarding" relies on that). A table used
across cog reloads must live outside the cog module: load_extension re-executes
cog modules, so a table there could exist twice.
"""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary


class KeyedLocks[K]:
    """`locks(key)`: the lock for `key`, made on first use. A key's lock lives
    while someone holds or waits on it, so idle keys don't pile up."""

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[K, asyncio.Lock] = WeakValueDictionary()

    def __call__(self, key: K) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def __contains__(self, key: object) -> bool:
        return key in self._locks

    def __len__(self) -> int:
        return len(self._locks)
