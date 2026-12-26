"""Per-member command cooldowns for commands that cost an external API call or
role edits per use.

    @app_commands.command(...)
    @per_member()
    async def contract(...): ...

A member on cooldown is told how long to wait (GuildTree.on_error), never
logged. The cooldown lives in memory (resets on restart), which is fine for
pacing.

A command that charges the cooldown itself, only past its refusals or not for
some members, or gives it back on a failure, keeps a `Cooldown` instead
(cogs.feedback, cogs.team_gifs) and answers with wait_text.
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
    """When each member last used something; in memory only (never persisted)."""

    def __init__(self, every: timedelta) -> None:
        self.every = every
        self._last: dict[int, datetime] = {}

    def wait(self, user_id: int, now: datetime) -> timedelta | None:
        """How long `user_id` must still wait, or None (and the use is counted)."""
        last = self._last.get(user_id)
        if last is not None and now - last < self.every:
            return self.every - (now - last)
        self._last = {u: t for u, t in self._last.items() if now - t < self.every}
        self._last[user_id] = now
        return None

    def forget(self, user_id: int) -> None:
        """Give `user_id`'s last use back (it failed)."""
        self._last.pop(user_id, None)
