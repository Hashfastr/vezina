"""Game status for the game text channel topic: period only.

  'EDM at CAR · 🏒 2nd period'
  'EDM at CAR · ⏱️ 1st intermission'

Text channels have no status field, and Discord allows only 2 topic edits per
10 minutes per channel, so the topic changes at most once per `MIN_INTERVAL`
and carries no time left (it would lag the voice channel status, which has the
per-minute clock: games.vc_status / games.intermission). Pure.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from vezina.games import vc_status
from vezina.games.intermission import Countdown
from vezina.games.live_render import period_label
from vezina.nhl.models import FINAL_STATES, PlayByPlay

MIN_INTERVAL = timedelta(minutes=5)


def clock_text(pbp: PlayByPlay) -> str | None:
    """vc_status.clock_status without the time left, or None before puck drop.

    The end of a regulation period and the NHL's intermission both read as what the
    intermission countdown shows ('⏱️ 1st intermission'; clock.period is the period
    that just ended, as in live_render.status_line), so an intermission costs one
    topic edit: none when the countdown starts or ends.
    """
    if pbp.state in FINAL_STATES:
        return vc_status.FINAL
    clock = pbp.clock
    if clock is None:
        return None
    label = period_label(clock.period, clock.period_type)
    left = vc_status.minutes_left(clock.time_remaining)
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


def intermission_text(period: int, ends: datetime, now: datetime) -> str | None:
    """'⏱️ 1st intermission' while the countdown runs; None once it's over."""
    if now >= ends:
        return None
    return f"⏱️ {period_label(period, 'REG')} intermission"


def status(clock: str | None, countdown: Countdown | None, now: datetime) -> str | None:
    """The running intermission countdown wins; otherwise the live tick's clock_text."""
    running = intermission_text(countdown.period, countdown.ends, now) if countdown else None
    return running or clock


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
