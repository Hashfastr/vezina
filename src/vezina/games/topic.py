"""Game status for the game text channel topic: period only.

  'EDM at CAR · 🏒 2nd period'
  'EDM at CAR · ⏱️ 1st intermission'

Text channels have no status field, and Discord allows only 2 topic edits per
10 minutes per channel, so the topic changes at most once per `MIN_INTERVAL`
and carries no time left (it would lag; `/period` has the clock). Pure.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from vezina.games.live_render import period_label
from vezina.nhl.models import FINAL_STATES, PlayByPlay, parse_clock

MIN_INTERVAL = timedelta(minutes=5)
FINAL = "🏁 Final"


def minutes_left(time_remaining: str) -> int | None:
    """'12:34' -> 13 (rounded up); None if unparseable."""
    seconds = parse_clock(time_remaining)
    return None if seconds is None else math.ceil(seconds / 60)


def clock_text(pbp: PlayByPlay) -> str | None:
    """The game's period from the NHL clock, or None before puck drop.

    The end of a regulation period and the NHL's intermission both read as
    '⏱️ 1st intermission' (clock.period is the period that just ended, as in
    live_render.status_line), so an intermission costs one topic edit.
    """
    if pbp.state in FINAL_STATES:
        return FINAL
    clock = pbp.clock
    if clock is None:
        return None
    label = period_label(clock.period, clock.period_type)
    left = minutes_left(clock.time_remaining)
    regulation = clock.period_type == "REG"
    if clock.in_intermission or (regulation and left == 0):
        return f"⏱️ {label} intermission"
    if clock.period_type == "SO":
        return "🏒 Shootout"
    if left is None:
        return f"🏒 {label}"
    if left == 0:  # the end of overtime (a regulation period's reads as its intermission)
        return f"⏱️ End of {label}"
    return f"🏒 {label} period" if regulation else f"🏒 {label}"


def topic(away: str, home: str, status: str | None) -> str:
    base = f"{away} at {home}"
    return f"{base} · {status}" if status else base


def should_update(
    text: str, last_text: str | None, last_at: datetime | None, now: datetime
) -> bool:
    """On change only, and at most once per MIN_INTERVAL."""
    if text == last_text:
        return False
    return last_at is None or now - last_at >= MIN_INTERVAL
