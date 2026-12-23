"""Per-member command cooldowns for commands that cost an external API call or
role edits per use.

    @app_commands.command(...)
    @per_member()
    async def contract(...): ...

A member on cooldown is told how long to wait (GuildTree.on_error), never
logged. The cooldown lives in memory (resets on restart), which is fine for
pacing.
"""

from __future__ import annotations

from discord import app_commands

COOLDOWN_SECONDS = 15.0


def per_member(seconds: float = COOLDOWN_SECONDS):
    """One use per `seconds` per member, across channels."""
    return app_commands.checks.cooldown(1, seconds, key=lambda i: i.user.id)


def cooldown_text(error: app_commands.CommandOnCooldown) -> str:
    wait = max(1, round(error.retry_after))
    return f"Slow down: you can use that again in {wait}s."
