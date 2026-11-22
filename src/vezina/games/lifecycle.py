"""Game channel lifecycle as a pure state machine.

Stored states (games.state): scheduled -> open -> live -> final -> archived.

`next_action` looks at the stored state, the NHL API gameState and the clock
and returns the single next step to apply, or None. Callers apply the action,
persist the new state and may call `next_action` again (e.g. a game first seen
while already live yields OpenChannels, then MarkLive).

Recovery rules (the bot may have been offline):
- a game already live when first seen still gets channels;
- a game already final when first seen gets channels only if it finished less
  than `archive_after_minutes` ago; otherwise it is quietly marked archived;
- postponed games never open, and an open postponed game is archived.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from vezina.config import GamesConfig
from vezina.nhl.models import FINAL_STATES, LIVE_STATES


class State(StrEnum):
    SCHEDULED = "scheduled"
    OPEN = "open"
    LIVE = "live"
    FINAL = "final"
    ARCHIVED = "archived"


@dataclass(frozen=True)
class OpenChannels:
    """Create the text + voice channels and post pre-game stats; state -> open."""


@dataclass(frozen=True)
class MarkLive:
    """State -> live."""


@dataclass(frozen=True)
class MarkFinal:
    """State -> final; record final_at = now."""


@dataclass(frozen=True)
class Archive:
    """Archive the text channel, delete voice + webhook (if any); state -> archived."""


Action = OpenChannels | MarkLive | MarkFinal | Archive


def _from_scheduled(
    api_state: str | None,
    start_utc: datetime,
    final_at: datetime | None,
    now: datetime,
    cfg: GamesConfig,
) -> Action | None:
    if api_state in FINAL_STATES:
        recent = final_at is not None and now < final_at + timedelta(
            minutes=cfg.archive_after_minutes
        )
        # Finished while we were away: unknown or long-past finish means no channels.
        return OpenChannels() if recent else Archive()
    if api_state in LIVE_STATES:
        return OpenChannels()
    if now >= start_utc - timedelta(minutes=cfg.open_before_minutes):
        return OpenChannels()
    return None


def next_action(
    row_state: str,
    api_state: str | None,
    start_utc: datetime,
    final_at: datetime | None,
    now: datetime,
    cfg: GamesConfig,
    *,
    postponed: bool = False,
) -> Action | None:
    """The next lifecycle step for a game, or None if nothing is due.

    `api_state` is None when the API did not report the game this time; only
    the time-based final -> archived step can happen then. `final_at` is when
    the game was first seen final (None if not yet).
    """
    state = State(row_state)
    if state is State.ARCHIVED or (api_state is None and state is not State.FINAL):
        return None
    if postponed:
        return None if state is State.SCHEDULED else Archive()
    if state is State.SCHEDULED:
        return _from_scheduled(api_state, start_utc, final_at, now, cfg)
    if state in (State.OPEN, State.LIVE) and api_state in FINAL_STATES:
        return MarkFinal()
    if state is State.OPEN and api_state in LIVE_STATES:
        return MarkLive()
    if state is State.FINAL:
        # A missing final_at should not happen; archive rather than keep channels forever.
        due = final_at is None or now >= final_at + timedelta(minutes=cfg.archive_after_minutes)
        return Archive() if due else None
    return None
