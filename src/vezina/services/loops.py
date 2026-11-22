"""Keep discord.ext.tasks loops alive.

A tasks.loop stops for good on any exception it doesn't retry itself (only
network/gateway errors are retried), so one bad row or parse error would end
mute expiry, feed polling or poll closing until a restart. `survive` goes
between @tasks.loop and the method and logs the error instead; the next
iteration runs normally.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

log = logging.getLogger(__name__)


def survive[**P](fn: Callable[P, Awaitable[Any]]) -> Callable[P, Coroutine[Any, Any, None]]:
    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            await fn(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background loop %s failed; it will run again", fn.__qualname__)

    return wrapper
