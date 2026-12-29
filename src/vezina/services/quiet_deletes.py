"""Messages the bot deletes that #mod-log needn't repost: housekeeping (the
link fixer's repost replaces the original), or moderation a report or one
#mod-log line already covers: #mod-log leaves their deletion out.

`mark` before deleting; the mod log `consume`s the id when Discord reports
the deletion. A delete refused `unmark`s it: a later one (a moderator's)
must show. Bounded: ids never reported age out.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

LIMIT = 1000


class QuietDeletes:
    def __init__(self, limit: int = LIMIT) -> None:
        self._ids: OrderedDict[int, None] = OrderedDict()
        self._limit = limit

    def add(self, message_id: int) -> None:
        self._ids[message_id] = None
        while len(self._ids) > self._limit:
            self._ids.popitem(last=False)

    def consume(self, message_id: int) -> bool:
        """Whether `message_id` was marked (forgetting it)."""
        return self._ids.pop(message_id, False) is None


def mark(bot: Any, message_id: int) -> None:
    """Mark a deletion as housekeeping (no-op on bots without the tracker)."""
    quiet = getattr(bot, "quiet_deletes", None)
    if isinstance(quiet, QuietDeletes):
        quiet.add(message_id)


def unmark(bot: Any, message_id: int) -> None:
    """Undo `mark`: the delete failed (no-op on bots without the tracker)."""
    quiet = getattr(bot, "quiet_deletes", None)
    if isinstance(quiet, QuietDeletes):
        quiet.consume(message_id)
