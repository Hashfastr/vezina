"""Game channel lifecycle as a pure state machine.

Stored states (games.state): scheduled -> open -> live -> final -> archived.

`next_action` looks at the stored state, the NHL API gameState and the clock
and returns the single next step to apply, or None. Callers apply the action,
persist the new state and may call `next_action` again (e.g. a game first seen
while already live yields OpenChannels, then MarkLive).

Recovery rules (the bot may have been offline):
- a game already live when first seen still gets channels;
- a game already final when first seen (the bot missed it) is quietly marked
  archived: no channels are opened for a finished game;
- postponed games never open, and an open postponed game is archived;
- a late game can cross midnight Eastern: once the NHL's "now" schedule has
  moved on to the new day it may no longer list it, so `previous_schedule_day`
  says when yesterday's schedule should be fetched too (`merge_schedules`).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Protocol
from zoneinfo import ZoneInfo

from vezina.config import GamesConfig
from vezina.nhl.models import FINAL_STATES, LIVE_STATES, ScheduledGame

EASTERN = ZoneInfo("America/New_York")  # the NHL's schedule days are Eastern
# Before this Eastern time, yesterday's late games may still be on (or just over).
EARLY_HOURS_END = time(6)


class State(StrEnum):
    SCHEDULED = "scheduled"
    OPEN = "open"
    LIVE = "live"
    FINAL = "final"
    ARCHIVED = "archived"


@dataclass(frozen=True)
class OpenChannels:
    """Create the text channel and post pre-game stats; state -> open."""


@dataclass(frozen=True)
class MarkLive:
    """State -> live."""


@dataclass(frozen=True)
class MarkFinal:
    """State -> final; record final_at = now."""


@dataclass(frozen=True)
class Archive:
    """Archive the text channel, delete the webhook and any old voice channel; state -> archived."""


Action = OpenChannels | MarkLive | MarkFinal | Archive


def _from_scheduled(
    api_state: str | None, start_utc: datetime, now: datetime, cfg: GamesConfig
) -> Action | None:
    if api_state in FINAL_STATES:
        # Finished while we were away (a scheduled row has no final_at): no channels.
        return Archive()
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
    summary_pending: bool = False,
) -> Action | None:
    """The next lifecycle step for a game, or None if nothing is due.

    `api_state` is None when the API did not report the game this time; only
    the time-based final -> archived step can happen then. `final_at` is when
    the game was first seen final (None if not yet). While its game summary
    is `summary_pending`, a final game isn't archived (its channel and webhook
    stay for the summary), for up to `summary_max_wait_minutes`.
    """
    state = State(row_state)
    if state is State.ARCHIVED or (api_state is None and state is not State.FINAL):
        return None
    if postponed:
        return None if state is State.SCHEDULED else Archive()
    if state is State.SCHEDULED:
        return _from_scheduled(api_state, start_utc, now, cfg)
    if state in (State.OPEN, State.LIVE) and api_state in FINAL_STATES:
        return MarkFinal()
    if state is State.OPEN and api_state in LIVE_STATES:
        return MarkLive()
    if state is State.FINAL:
        # A missing final_at should not happen; archive rather than keep channels forever.
        if final_at is None:
            return Archive()
        waited = now - final_at
        due = waited >= timedelta(minutes=cfg.archive_after_minutes)
        held = summary_pending and waited < timedelta(minutes=cfg.summary_max_wait_minutes)
        return Archive() if due and not held else None
    return None


class _StoredGame(Protocol):
    @property
    def game_id(self) -> int: ...
    @property
    def state(self) -> str: ...
    @property
    def start_utc(self) -> datetime: ...


_PENDING = frozenset({State.SCHEDULED, State.OPEN, State.LIVE})


def previous_schedule_day(
    now: datetime, stored: Iterable[_StoredGame], listed: Collection[int]
) -> date | None:
    """Yesterday's Eastern date if its schedule may hold games that today's
    (`/schedule/now`) no longer lists, else None (so it isn't fetched).

    That is during the early-morning Eastern hours, when last night's late games
    can still be on, or when a stored game that is not over yet (scheduled, open
    or live) started since yesterday's Eastern midnight but is missing from
    today's schedule (`listed`: the game ids it reported).
    """
    local = now.astimezone(EASTERN)
    yesterday = local.date() - timedelta(days=1)
    if local.time() < EARLY_HOURS_END:
        return yesterday
    # midnight is never skipped or repeated by a DST change (those are at 02:00)
    since = datetime.combine(yesterday, time(), EASTERN)
    for game in stored:
        if game.state in _PENDING and game.game_id not in listed and since <= game.start_utc <= now:
            return yesterday
    return None


def merge_schedules(*schedules: Iterable[ScheduledGame]) -> dict[int, ScheduledGame]:
    """Games by id, from oldest to newest schedule: a later one wins on conflicts."""
    return {game.id: game for schedule in schedules for game in schedule}
