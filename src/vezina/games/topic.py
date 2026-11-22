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
from vezina.games.live_render import period_label
from vezina.nhl.models import PlayByPlay

MIN_INTERVAL = timedelta(minutes=5)


def clock_text(pbp: PlayByPlay) -> str | None:
    """vc_status.clock_status without the time left, or None before puck drop."""
    text = vc_status.clock_status(pbp)
    clock = pbp.clock
    if clock is not None and text and text.startswith("⏱️ End of") and clock.period_type == "REG":
        # what the intermission countdown will show next: one topic edit, not two
        return f"⏱️ {period_label(clock.period, 'REG')} intermission"
    if text is None or clock is None or " min left" not in text:
        return text
    label = period_label(clock.period, clock.period_type)
    return f"🏒 {label} period" if clock.period_type == "REG" else f"🏒 {label}"


def intermission_text(period: int, ends: datetime, now: datetime) -> str | None:
    """'⏱️ 1st intermission' while the countdown runs; None once it's over."""
    if now >= ends:
        return None
    return f"⏱️ {period_label(period, 'REG')} intermission"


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
