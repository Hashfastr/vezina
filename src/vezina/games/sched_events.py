"""NHL games as Discord guild scheduled events: pure planning and rendering.

`cogs.game_events` syncs every few minutes: it fetches the schedule for the
next `games.events_days` days, the guild's scheduled events and its own
`game_events` rows (`games.event_store`), and applies what `plan` returns.

Rules:
- every game starting in the window gets an EXTERNAL event (what: "Oilers at
  Hurricanes", when: puck drop to + 3.5 h, where: arena and city,
  description: the networks from the schedule's tvBroadcasts), earliest games
  first;
- Discord ends an external event at its end time: a game still on near then
  has its event's end pushed back (`due_extensions`) until it is done;
- a guild holds at most 100 scheduled events, the server's own included: when
  the games don't fit, the latest are left out (or bumped to make room for an
  earlier one) and put in as slots free up;
- an event is deleted when its game is done (`game_done`: its channels are
  archived or gone, or it ended without channels), postponed, moved out of the
  window, or missing from two schedules in a row (one empty or partial reply
  doesn't delete anything); a moved game's event is moved;
- an untracked event the bot made (its row failed to save) for a listed game
  is adopted (`adoptions`), not duplicated;
- an event a moderator deleted or cancelled by hand is "dismissed": never
  recreated (the moderators decided, the bot doesn't fight them).
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from vezina.games.render import broadcast_lines
from vezina.nhl.models import FINAL_STATES, PRE_GAME_STATES, ScheduledGame
from vezina.nhl.teams import BY_ABBREV
from vezina.services.text import clip

EVENT_CAP = 100  # Discord's limit of scheduled + active events per guild
NAME_MAX = 100
LOCATION_MAX = 100
DESCRIPTION_MAX = 1000
GAME_LENGTH = timedelta(hours=3, minutes=30)  # end time (required for external events)
# a started game's event ending this soon while the game isn't done is extended
# to at least EXTEND_TO from now (Discord ends external events at their end time)
EXTEND_WITHIN = timedelta(minutes=30)
EXTEND_TO = timedelta(hours=1)
# Discord rejects an event starting in the past: games this close to puck drop
# get no new event
CREATE_LEAD = timedelta(minutes=5)
# a started game's event is kept until the game is done; if nothing ever says
# so (the games table lost track of it), it is deleted this long after puck drop
# (and never extended past it)
STALE_AFTER = timedelta(hours=8)
# dismissed rows are forgotten this long after their game's start
FORGET_AFTER = timedelta(days=2)
MAX_CREATES = 50  # per sync: the rest follow next time (Discord rate-limits creates)

# EventStatus values (discord.EventStatus.value): only these count toward the cap
SCHEDULED, ACTIVE, COMPLETED, CANCELLED = 1, 2, 3, 4
LIVE_STATUSES = frozenset({SCHEDULED, ACTIVE})

# Arena cities (the schedule names the arena, not its city). Neutral-site games
# (the NHL's Global Series, outdoor games) get the arena only.
HOME_CITY = {
    "ANA": "Anaheim, CA",
    "BOS": "Boston, MA",
    "BUF": "Buffalo, NY",
    "CAR": "Raleigh, NC",
    "CBJ": "Columbus, OH",
    "CGY": "Calgary, AB",
    "CHI": "Chicago, IL",
    "COL": "Denver, CO",
    "DAL": "Dallas, TX",
    "DET": "Detroit, MI",
    "EDM": "Edmonton, AB",
    "FLA": "Sunrise, FL",
    "LAK": "Los Angeles, CA",
    "MIN": "St. Paul, MN",
    "MTL": "Montréal, QC",
    "NJD": "Newark, NJ",
    "NSH": "Nashville, TN",
    "NYI": "Elmont, NY",
    "NYR": "New York, NY",
    "OTT": "Ottawa, ON",
    "PHI": "Philadelphia, PA",
    "PIT": "Pittsburgh, PA",
    "SEA": "Seattle, WA",
    "SJS": "San Jose, CA",
    "STL": "St. Louis, MO",
    "TBL": "Tampa, FL",
    "TOR": "Toronto, ON",
    "UTA": "Salt Lake City, UT",
    "VAN": "Vancouver, BC",
    "VGK": "Las Vegas, NV",
    "WPG": "Winnipeg, MB",
    "WSH": "Washington, DC",
}


# ---- rendering ---------------------------------------------------------------


def _common(abbrev: str) -> str:
    team = BY_ABBREV.get(abbrev)
    return team.common_name if team else abbrev


def _full(abbrev: str) -> str:
    team = BY_ABBREV.get(abbrev)
    return team.name if team else abbrev


def event_name(away: str, home: str) -> str:
    """'Oilers at Hurricanes' (away at home)."""
    return clip(f"{_common(away)} at {_common(home)}", NAME_MAX)


def event_location(game: ScheduledGame) -> str:
    """'Lenovo Center, Raleigh, NC': the arena and, unless the game is at a
    neutral site, the home team's city. Never empty (Discord requires one)."""
    city = None if game.neutral_site else HOME_CITY.get(game.home)
    parts = [p for p in (game.venue.strip(), city) if p]
    return clip(", ".join(parts) or f"{_full(game.home)} home game", LOCATION_MAX)


def event_url(guild_id: int, event_id: int) -> str:
    """The link that opens a scheduled event in Discord."""
    return f"https://discord.com/events/{guild_id}/{event_id}"


def event_description(game: ScheduledGame) -> str:
    """The networks showing the game, one line per country."""
    tv = broadcast_lines(list(game.broadcasts), game.away, game.home)
    return clip("\n".join(tv) or "TV listings not announced yet", DESCRIPTION_MAX)


@dataclass(frozen=True)
class EventSpec:
    """What a game's event should say."""

    game_id: int
    name: str
    description: str
    location: str
    start: datetime
    end: datetime

    @property
    def fingerprint(self) -> str:
        """Changes whenever any field does: stored to tell when to edit."""
        text = "\x1f".join(
            [
                self.name,
                self.description,
                self.location,
                self.start.isoformat(),
                self.end.isoformat(),
            ]
        )
        return hashlib.sha256(text.encode()).hexdigest()[:32]


def event_spec(game: ScheduledGame) -> EventSpec:
    return EventSpec(
        game_id=game.id,
        name=event_name(game.away, game.home),
        description=event_description(game),
        location=event_location(game),
        start=game.start_utc,
        end=game.start_utc + GAME_LENGTH,
    )


# ---- when a game is over ------------------------------------------------------


def game_done(
    row_state: str | None,
    api_state: str | None,
    has_channels: bool,
    channel_parked: bool,
) -> bool:
    """Whether a game's event should go: its channels are archived (the games
    row is archived, or its text channel is gone or parked in Archive; the
    caller decides `channel_parked`, see cogs.game_events._game_status), or it
    is over and never had channels (`row_state` None: the games table doesn't
    know it). A finished game with open channels keeps its event until they
    are archived."""
    if row_state == "archived" or (has_channels and channel_parked):
        return True
    finished = api_state in FINAL_STATES or row_state == "final"
    return finished and not has_channels


# ---- planning ------------------------------------------------------------------


@dataclass(frozen=True)
class Tracked:
    """A `game_events` row."""

    game_id: int
    event_id: int | None
    start_utc: datetime
    fingerprint: str = ""
    dismissed: bool = False


@dataclass(frozen=True)
class Create:
    spec: EventSpec


@dataclass(frozen=True)
class Update:
    event_id: int
    spec: EventSpec
    move: bool  # also change the start/end times (False once the game started)


@dataclass(frozen=True)
class Delete:
    game_id: int
    event_id: int
    reason: str
    forget: bool = True  # drop the row (False: keep it, dismissed)


@dataclass(frozen=True)
class Dismiss:
    """The event is gone or cancelled by hand: remember not to recreate it."""

    game_id: int
    event_id: int
    by_hand: bool = True  # False: gone after puck drop (Discord ends events itself)


@dataclass
class Plan:
    deletes: list[Delete] = field(default_factory=list)
    dismisses: list[Dismiss] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    creates: list[Create] = field(default_factory=list)
    forget: list[int] = field(default_factory=list)  # rows to drop, no Discord call
    waiting: int = 0  # games left out for lack of slots (or MAX_CREATES)
    # upcoming tracked games this schedule doesn't list: their events are kept
    # (pass these as the next plan's `missing`: deleted if still unlisted then)
    missing: list[int] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.deletes or self.dismisses or self.updates or self.creates or self.forget)


def plan(
    *,
    now: datetime,
    days: int,
    schedule: Mapping[int, ScheduledGame],
    tracked: Iterable[Tracked],
    events: Mapping[int, int],
    done: Collection[int],
    missing: Collection[int] = (),
    reserve: int = 0,
    cap: int = EVENT_CAP,
    max_creates: int = MAX_CREATES,
) -> Plan:
    """What to change so the guild's events match the schedule.

    - `schedule`: every game the NHL lists for the window, by id;
    - `tracked`: the `game_events` rows;
    - `events`: every scheduled event in the guild, event id -> status value;
    - `done`: ids of games whose event should go (see `game_done`);
    - `missing`: the previous plan's `Plan.missing`: an upcoming game unlisted
      again is deleted (once, it may be a bad schedule reply);
    - `reserve`: slots kept free for the server's own events.
    """
    out = Plan()
    window_end = now + timedelta(days=days)
    rows = {t.game_id: t for t in tracked}
    ours = {t.event_id for t in rows.values() if t.event_id is not None}
    foreign = sum(1 for eid, s in events.items() if eid not in ours and s in LIVE_STATUSES)

    started: list[tuple[Tracked, ScheduledGame | None]] = []  # kept whatever the cap
    pending: dict[int, Tracked] = {}  # not started: compete for slots with new games
    for row in rows.values():
        game = schedule.get(row.game_id)
        if row.event_id is None:
            if row.dismissed and row.start_utc + FORGET_AFTER > now:
                continue
            out.forget.append(row.game_id)  # a dismissed game long past, or a stray row
            continue
        status = events.get(row.event_id)
        if status is None or status == CANCELLED:
            # deleted or cancelled by hand (deleting a cancelled one tidies the list)
            by_hand = status == CANCELLED or row.start_utc > now
            out.dismisses.append(Dismiss(row.game_id, row.event_id, by_hand))
            if status == CANCELLED:
                out.deletes.append(Delete(row.game_id, row.event_id, "cancelled", forget=False))
            continue
        if status == COMPLETED or row.game_id in done:
            out.deletes.append(Delete(row.game_id, row.event_id, "game over"))
            continue
        if game is not None and game.postponed:
            out.deletes.append(Delete(row.game_id, row.event_id, "postponed"))
            continue
        start = game.start_utc if game is not None else row.start_utc
        if status == ACTIVE or start <= now:
            if game is None and now >= row.start_utc + STALE_AFTER:
                out.deletes.append(Delete(row.game_id, row.event_id, "game over"))
            else:
                started.append((row, game))
            continue
        if game is None and row.game_id not in missing:
            out.missing.append(row.game_id)  # keeps its event (and slot) for now
            continue
        if game is None or game.state not in PRE_GAME_STATES or start > window_end:
            out.deletes.append(Delete(row.game_id, row.event_id, "no longer scheduled"))
            continue
        pending[row.game_id] = row

    candidates = [
        g
        for g in schedule.values()
        if g.id in pending
        or (
            g.id not in rows
            and g.id not in done
            and not g.postponed
            and g.state in PRE_GAME_STATES
            and now + CREATE_LEAD < g.start_utc <= window_end
        )
    ]
    candidates.sort(key=lambda g: (g.start_utc, g.id))
    slots = max(0, cap - reserve - foreign - len(started) - len(out.missing))

    for row, game in started:
        if game is None or row.event_id is None:
            continue
        spec = event_spec(game)
        if spec.fingerprint != row.fingerprint:
            out.updates.append(Update(row.event_id, spec, move=False))

    # slots go earliest first to the events kept and those created this sync: a
    # new game over MAX_CREATES takes none, so it bumps nothing until its turn
    used = creates = 0
    for game in candidates:
        row = pending.get(game.id)
        if row is None and creates >= max_creates:
            out.waiting += 1
            continue
        if used >= slots:
            if row is not None and row.event_id is not None:  # bumped by an earlier game
                out.deletes.append(Delete(game.id, row.event_id, "bumped for an earlier game"))
            out.waiting += 1
            continue
        used += 1
        spec = event_spec(game)
        if row is None:
            creates += 1
            out.creates.append(Create(spec))
        elif row.event_id is not None and spec.fingerprint != row.fingerprint:
            out.updates.append(Update(row.event_id, spec, move=True))
    return out


def adoptions(
    schedule: Mapping[int, ScheduledGame],
    tracked: Iterable[Tracked],
    untracked: Mapping[int, tuple[str, datetime]],
) -> dict[int, int]:
    """Game id -> event id for the bot's own live events no row tracks
    (`untracked`: event id -> (name, start)), matched by name and start to a
    listed game that has no row: made, but their row failed to save. Adopted,
    they are kept and edited instead of duplicated. One per game, lowest id."""
    known = {t.game_id for t in tracked}
    by_key = {
        (event_name(g.away, g.home), g.start_utc): g.id
        for g in schedule.values()
        if g.id not in known
    }
    out: dict[int, int] = {}
    for event_id in sorted(untracked):
        game_id = by_key.get(untracked[event_id])
        if game_id is not None and game_id not in out:
            out[game_id] = event_id
    return out


def due_starts(
    tracked: Iterable[Tracked], events: Mapping[int, int], now: datetime
) -> list[tuple[int, int]]:
    """(game id, event id) of events still SCHEDULED past their game's puck drop:
    to be started, so Discord shows them as live."""
    return [
        (t.game_id, t.event_id)
        for t in tracked
        if t.event_id is not None
        and not t.dismissed
        and events.get(t.event_id) == SCHEDULED
        and t.start_utc <= now < t.start_utc + GAME_LENGTH
    ]


def due_extensions(
    tracked: Iterable[Tracked],
    ends: Mapping[int, datetime],
    done: Collection[int],
    now: datetime,
) -> list[tuple[int, int, datetime]]:
    """(game id, event id, new end time) of started games' events ending within
    EXTEND_WITHIN though the game isn't done (`ends`: event id -> end time of
    the guild's SCHEDULED/ACTIVE events). Discord would end them while the game
    (or its channels) is still on: the end moves to EXTEND_TO from now, never
    past STALE_AFTER after puck drop. The sync doesn't undo it: a started
    game's event is edited without its times (`Update.move` False)."""
    out: list[tuple[int, int, datetime]] = []
    for t in tracked:
        if t.event_id is None or t.dismissed or t.game_id in done or t.start_utc > now:
            continue
        end = ends.get(t.event_id)
        if end is None or end - now > EXTEND_WITHIN:
            continue
        new_end = min(max(end, now + EXTEND_TO), t.start_utc + STALE_AFTER)
        if new_end > end:
            out.append((t.game_id, t.event_id, new_end))
    return out
