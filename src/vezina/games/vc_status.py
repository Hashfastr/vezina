"""Rough game clock for the game voice channel status: '🏒 2nd · 13 min left'.

Pure. The Live cog sets it from each live tick, at most once per
`MIN_INTERVAL` unless the game went final; the intermission countdown
(games.intermission) owns the status while it runs.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from vezina.games.live_render import period_label
from vezina.nhl.models import FINAL_STATES, PlayByPlay

MIN_INTERVAL = timedelta(seconds=60)
FINAL = "🏁 Final"


def minutes_left(time_remaining: str) -> int | None:
    """'12:34' -> 13 (rounded up); None if unparseable."""
    mins, _, secs = time_remaining.partition(":")
    if not (mins.isdigit() and secs.isdigit()):
        return None
    return math.ceil((int(mins) * 60 + int(secs)) / 60)


def clock_status(pbp: PlayByPlay) -> str | None:
    """Status text for the game's current point, or None before puck drop."""
    if pbp.state in FINAL_STATES:
        return FINAL
    clock = pbp.clock
    if clock is None:
        return None
    label = period_label(clock.period, clock.period_type)
    if clock.in_intermission:
        # normally the bot's countdown owns the status; this is the NHL-clock fallback
        left = minutes_left(clock.time_remaining)
        if left:
            return f"⏱️ {label} intermission · {left} min left"
        return f"⏱️ {label} intermission"
    if clock.period_type == "SO":
        return "🏒 Shootout"
    left = minutes_left(clock.time_remaining)
    if left is None:
        return f"🏒 {label}"
    if left == 0:
        return f"⏱️ End of {label}"
    return f"🏒 {label} · {left} min left"


def should_update(
    text: str | None, last_text: str | None, last_at: datetime | None, now: datetime
) -> bool:
    """Only on change, and at most once per MIN_INTERVAL (going final is immediate)."""
    if text is None or text == last_text:
        return False
    return text == FINAL or last_at is None or now - last_at >= MIN_INTERVAL
