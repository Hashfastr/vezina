"""One onboarding role change at a time per member (cogs.onboarding).

The flow applies a finished member's completion roles and marks completion
under member_lock; the gate re-reads the profile and adds Unverified under the
same lock, so it never puts Unverified back on a member who just finished.
Kept outside the cog module: load_extension re-executes cog modules, and
cogs.exile imports cogs.onboarding, so a lock table there could exist twice.
"""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

# a member's lock lives while someone holds or waits on it
_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def member_lock(user_id: int) -> asyncio.Lock:
    lock = _locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[user_id] = lock
    return lock
