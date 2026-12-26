"""Per-member limit on reaction-role picks (cogs.roles' #team-select,
cogs.role_select's #role-select): at most `limit` picks within `window`
seconds. Toggling a pick in a loop costs role edits and audit-log entries for
the whole bot; a normal pick never waits. In memory only (resets on restart).
Each selector keeps its own PickLimit, so one's picks don't spend the other's.
"""

from __future__ import annotations

import time


class PickLimit:
    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self.recent: dict[int, list[float]] = {}  # member -> recent picks (monotonic)
        self.swept = 0.0  # when stale `recent` entries were last dropped

    def too_fast(self, user_id: int) -> bool:
        """True once a member made `limit` picks within `window` seconds; a
        refused pick isn't counted."""
        now = time.monotonic()
        if now - self.swept >= self.window:  # forget members with no recent pick
            self.recent = {u: ts for u, ts in self.recent.items() if now - ts[-1] < self.window}
            self.swept = now
        recent = [t for t in self.recent.get(user_id, []) if now - t < self.window]
        if len(recent) >= self.limit:
            self.recent[user_id] = recent
            return True
        self.recent[user_id] = [*recent, now]
        return False
