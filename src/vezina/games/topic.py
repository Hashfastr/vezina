"""Rough game status for the game text channel topic.

  'EDM at CAR · 🏒 2nd · ~10 min left'
  'EDM at CAR · ⏱️ 1st intermission · ~15 min left'

Text channels have no status field, and Discord allows only 2 topic edits per
10 minutes per channel, so the topic changes at most once per `MIN_INTERVAL`
with times rounded up to `ROUND_MINUTES`. The per-minute version lives in the
voice channel status (games.vc_status / games.intermission). Pure.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from vezina.games import vc_status
from vezina.games.live_render import period_label
from vezina.nhl.models import PlayByPlay

MIN_INTERVAL = timedelta(minutes=5)
ROUND_MINUTES = 5


def rough_minutes(seconds: float) -> int:
    """Seconds left -> minutes rounded up to a multiple of ROUND_MINUTES (0 stays 0)."""
    if seconds <= 0:
        return 0
    return math.ceil(seconds / 60 / ROUND_MINUTES) * ROUND_MINUTES


def clock_text(pbp: PlayByPlay) -> str | None:
    """Like vc_status.clock_status, with time left rounded for the slow topic."""
    text = vc_status.clock_status(pbp)
    clock = pbp.clock
    if text is None or clock is None or " min left" not in text:
        return text
    left = vc_status.minutes_left(clock.time_remaining) or 0
    label = period_label(clock.period, clock.period_type)
    return f"🏒 {label} · ~{rough_minutes(left * 60)} min left"


def intermission_text(period: int, ends: datetime, now: datetime) -> str | None:
    minutes = rough_minutes((ends - now).total_seconds())
    if minutes == 0:
        return None
    return f"⏱️ {period_label(period, 'REG')} intermission · ~{minutes} min left"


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
