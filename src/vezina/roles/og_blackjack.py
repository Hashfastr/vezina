"""/setup-og (cogs.setup_og, temporary): the OG Blackjack role for everyone in
the server when it ran. Who gets it and what the admin and #mod-log are told.

The role grants no permission, isn't hoisted or mentionable and has no colour,
so it sits at the bottom of the role order (roles.order puts uncoloured roles
last, where Discord creates new ones). /setup creates it too (layout.spec):
only its holders and moderators may see and join the freaks voice channels.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

OG_BLACKJACK = "OG Blackjack"


@dataclass
class OgTargets:
    """The server's members sorted for /setup-og."""

    give: list[Any]  # members without the role
    holding: int  # already hold it: skipped
    exiled: int  # exiled: skipped (exile takes any new role off them again)


def og_targets(members: Iterable[Any], role_id: int, exiled_ids: set[int]) -> OgTargets:
    """Every member but bots, those holding the role and the exiled."""
    targets = OgTargets([], 0, 0)
    for member in members:
        if member.bot:
            continue
        if any(r.id == role_id for r in member.roles):
            targets.holding += 1
        elif member.id in exiled_ids:
            targets.exiled += 1
        else:
            targets.give.append(member)
    return targets


@dataclass
class OgRun:
    """What a /setup-og run did."""

    created: bool
    given: int
    holding: int
    exiled: int
    left: int = 0  # left the server while it ran
    failed: int = 0
    stopped: str | None = None  # why it stopped early (Discord refused the role)


def og_progress(done: int, total: int) -> str:
    return f"Giving {OG_BLACKJACK}: {done}/{total}…"


def og_summary(run: OgRun) -> str:
    """The admin's reply."""
    lines = [
        f"{'Created' if run.created else 'Found'} the {OG_BLACKJACK} role.",
        f"Given to {run.given} members; {run.holding} already had it.",
    ]
    if run.exiled:
        lines.append(f"Skipped {run.exiled} exiled.")
    if run.left:
        lines.append(f"{run.left} left the server meanwhile.")
    if run.failed:
        lines.append(f"⚠️ {run.failed} failed (see the bot log): rerun /setup-og.")
    if run.stopped:
        lines.append(f"⚠️ Stopped: {run.stopped}")
    return "\n".join(lines)


def og_log_line(actor_id: int, run: OgRun) -> str:
    """The #mod-log line."""
    created = ", creating the role" if run.created else ""
    line = f"🃏 <@{actor_id}> ran /setup-og{created}: {OG_BLACKJACK} given to {run.given} members"
    if run.failed or run.stopped:
        line += " (incomplete)"
    return line
