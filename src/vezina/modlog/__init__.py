"""Moderation log: one short line per event in #mod-log, and every event (with
more detail) as JSON Lines on disk for later lookback.

- `format`: the #mod-log lines (pure).
- `journal`: the JSON Lines file (`[modlog] path`, default next to the database).
- `cogs.modlog`: the listeners and the batched #mod-log poster.

Other features log through `record`, which works with or without the cog
loaded (tests, or a bot whose #mod-log is missing).
"""

from __future__ import annotations

from typing import Any

COG_NAME = "ModLog"


def record(bot: Any, kind: str, line: str | None = None, **data: Any) -> bool:
    """Journal an event (kind + data) and queue `line` for #mod-log. Returns
    whether the line was queued (False: no ModLog cog, so the caller may post
    it itself)."""
    journal = getattr(bot, "journal", None)
    if journal is not None:
        journal.write(kind, line=line, **data)
    if line is None:
        return False
    get_cog = getattr(bot, "get_cog", None)
    cog = get_cog(COG_NAME) if callable(get_cog) else None
    queue = getattr(cog, "queue", None)
    if not callable(queue):
        return False
    queue(line)
    return True
