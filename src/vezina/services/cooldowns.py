"""Per-member command cooldowns for commands that cost an external API call or
role edits per use.

    @app_commands.command(...)
    @per_member()
    async def contract(...): ...

A member on cooldown is told how long to wait (GuildTree.on_error), never
logged. The cooldown lives in memory (resets on restart), which is fine for
pacing.

A command that charges the cooldown itself, only past its refusals or not for
some members, gives it back on a failure, or allows a few uses per window,
keeps a `Cooldown` instead (cogs.feedback, cogs.team_gifs, cogs.member_reports)
and answers with wait_text.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from discord import app_commands

COOLDOWN_SECONDS = 15.0


def per_member(seconds: float = COOLDOWN_SECONDS):
    """One use per `seconds` per member, across channels."""
    return app_commands.checks.cooldown(1, seconds, key=lambda i: i.user.id)


def cooldown_text(error: app_commands.CommandOnCooldown) -> str:
    return wait_text(error.retry_after)


def wait_text(seconds: float) -> str:
    return f"Slow down: you can use that again in {max(1, round(seconds))}s."


class Cooldown:
    """When each member used something: at most `uses` uses within `every`
    (one by default); in memory only (never persisted)."""

    def __init__(self, every: timedelta, uses: int = 1) -> None:
        self.every = every
        self.uses = uses
        self._used: dict[int, list[datetime]] = {}  # member -> their recent uses, oldest first

    def wait(self, user_id: int, now: datetime) -> timedelta | None:
        """How long `user_id` must still wait, or None (and the use is counted)."""
        recent = [t for t in self._used.get(user_id, []) if now - t < self.every]
        if len(recent) >= self.uses:
            return self.every - (now - recent[-self.uses])
        self._used = {u: ts for u, ts in self._used.items() if now - ts[-1] < self.every}
        self._used[user_id] = [*recent, now]
        return None

    def forget(self, user_id: int) -> None:
        """Give `user_id`'s last use back (it failed)."""
        used = self._used.get(user_id)
        if used:
            used.pop()
        if not used:
            self._used.pop(user_id, None)
