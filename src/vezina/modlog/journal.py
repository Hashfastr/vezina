"""The moderation journal: one JSON object per line, appended, never rewritten.

Search it with grep or jq, e.g. everything about one member:
    jq -c 'select(.user_id == 123 or .author_id == 123 or .target_id == 123)' modlog.jsonl
Every record has "ts" (UTC ISO-8601) and "kind" (join, leave, delete,
bulk_delete, edit, audit, exile, unexile, cutover, mod_action, ...).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vezina.config import Config

log = logging.getLogger(__name__)
FILE_NAME = "modlog.jsonl"


def journal_path(config: Config) -> Path | None:
    """`[modlog] path`, else modlog.jsonl beside the database; None for an
    in-memory database (nothing on disk to sit beside)."""
    if config.modlog.path:
        return Path(config.modlog.path)
    db_path = config.bot.db_path
    if not db_path or db_path == ":memory:":
        return None
    return Path(db_path).parent / FILE_NAME


def jsonable(value: Any) -> Any:
    """json.dumps fallback: times as ISO, Discord objects as their id, sets as lists."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, set | frozenset | tuple):
        return list(value)
    if isinstance(getattr(value, "id", None), int):
        return value.id
    return str(value)


def encode(kind: str, data: dict[str, Any], now: datetime | None = None) -> str:
    record = {"ts": (now or datetime.now(UTC)).isoformat(), "kind": kind, **data}
    return json.dumps(record, default=jsonable, ensure_ascii=False, separators=(",", ":"))


class Journal:
    """Appends records to `path` (None: records are dropped)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._failed = False

    def write(self, kind: str, **data: Any) -> None:
        if self.path is None:
            return
        line = encode(kind, data)
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            if not self._failed:  # once, not once per event
                log.exception("could not write the moderation journal %s", self.path)
            self._failed = True
        else:
            self._failed = False
