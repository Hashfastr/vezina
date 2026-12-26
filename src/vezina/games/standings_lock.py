"""One #standings refresh at a time (cogs.standings): the loop, /standings
refresh, /refresh and /setup refresh take it, so two of them can't both post a
new message. Kept outside the cog module: load_extension re-executes cog
modules, so a lock there would exist twice across a reload. It lives while
someone holds or waits on it, so it never outlives the event loop it is used
in.
"""

from __future__ import annotations

import asyncio

from vezina.services.locks import KeyedLocks

_locks = KeyedLocks[str]()


def standings_lock() -> asyncio.Lock:
    return _locks("standings")
