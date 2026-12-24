"""One /setup or /cutover run at a time.

Each run snapshots the guild and creates what is missing (roles, channels,
pinned guides), so two overlapping runs (two admins, or /setup during
/cutover run) would both create them. The lock lives on the bot, not in a cog
module: load_extension re-executes cog modules, which would make a second lock.
"""

from __future__ import annotations

import asyncio
from typing import Any

SETUP_RUNNING = "Setup is already running (/setup or /cutover run): try again when it has finished."


def setup_lock(bot: Any) -> asyncio.Lock:
    """The bot's setup lock, made on first use. Callers check `locked()` and
    refuse rather than queue a second run behind the first."""
    lock = getattr(bot, "setup_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        bot.setup_lock = lock
    return lock
