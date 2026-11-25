"""Remember what a bot message last showed, so loops skip Discord edits when
the data behind it hasn't changed.

Each message's state lives in db kv under its own key as JSON
`{"fp": <fingerprint of the data drawn>, "at": <when it was drawn>}`. A loop
fingerprints its fresh data and redraws only when the fingerprint differs or
the drawing is older than `max_age`: the periodic redraw repairs a message
gone stale some other way (edited or deleted by hand, a lost kv row).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any

from vezina.db import Database


def fingerprint(data: Any) -> str:
    """Stable digest of JSON-able `data` (dates and other values via str)."""
    text = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


async def is_current(db: Database, key: str, fp: str, now: datetime, max_age: timedelta) -> bool:
    """True if `fp` is what was last drawn under `key`, less than `max_age` ago."""
    raw = await db.kv_get(key)
    if not raw:
        return False
    try:
        state = json.loads(raw)
        drawn_at = datetime.fromisoformat(state["at"])
    except (ValueError, KeyError, TypeError):
        return False
    return state.get("fp") == fp and now - drawn_at < max_age


async def mark_drawn(db: Database, key: str, fp: str, now: datetime) -> None:
    await db.kv_set(key, json.dumps({"fp": fp, "at": now.isoformat()}))


async def forget(db: Database, key: str) -> None:
    """Drop the state so the next check redraws."""
    await db.kv_delete(key)
