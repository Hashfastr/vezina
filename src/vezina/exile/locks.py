"""One exile change at a time per user (cogs.exile).

Exiling (enforce, a join, a role gained, /exile add) re-checks the list and
strips roles under exile_lock; letting out (/exile remove, config.toml sync)
takes them off the list and gives the roles back under the same lock. Without
it a pass that read "exiled" just before a release could strip the member
again after it, leaving them in #exile while off the list. Kept outside the
cog module: load_extension re-executes cog modules, so a lock table there
could exist twice. Taken before onboarding.locks.member_lock, never after.
"""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

# a user's lock lives while someone holds or waits on it
_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def exile_lock(user_id: int) -> asyncio.Lock:
    lock = _locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[user_id] = lock
    return lock
