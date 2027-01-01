"""Time on ice from a game's shift chart (NHLClient.shift_charts): seconds per
skater, and how long each forward line and defence pair played together. Pure:
no I/O."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from vezina.nhl.models import parse_clock

log = logging.getLogger(__name__)

SHIFT_TYPE_CODE = 517  # a shift-chart row that is a shift (505 rows are goals)
FORWARD_POSITIONS = ("C", "L", "R")
DEFENCE_POSITION = "D"
GOALIE_POSITION = "G"
# a unit lists its players centre, left wing, right wing, then defence
_POSITION_ORDER = {p: i for i, p in enumerate((*FORWARD_POSITIONS, DEFENCE_POSITION))}


@dataclass(frozen=True)
class Shift:
    """One player's shift: on the ice from `start` to `end`, in seconds into `period`."""

    player_id: int
    team: str  # abbrev
    period: int
    start: int
    end: int


@dataclass(frozen=True)
class Skater:
    """A player dressed for the game, from the boxscore (goalies included)."""

    player_id: int
    name: str  # boxscore name.default: "J. Staal"
    team: str  # abbrev
    position: str  # C, L, R, D or G


type Unit = tuple[Skater, ...]


@dataclass(frozen=True)
class Units:
    """Seconds each forward line and defence pair played together, per team
    abbrev; each list longest first."""

    lines: dict[str, list[tuple[Unit, int]]]
    pairs: dict[str, list[tuple[Unit, int]]]


def _clock(text: Any) -> int:
    seconds = parse_clock(text)
    if seconds is None:
        raise ValueError(f"bad clock {text!r}")
    return seconds


def parse_shifts(data: dict[str, Any]) -> list[Shift]:
    """The shifts of a shift-chart response. Goal rows, open shifts (a live
    game's current shift has no duration or end yet) and empty shifts are
    skipped; a malformed row is logged and skipped."""
    shifts = []
    for row in data.get("data") or ():
        try:
            if row["typeCode"] != SHIFT_TYPE_CODE:
                continue
            if not (row.get("duration") and row.get("startTime") and row.get("endTime")):
                continue
            shift = Shift(
                player_id=int(row["playerId"]),
                team=str(row["teamAbbrev"]),
                period=int(row["period"]),
                start=_clock(row["startTime"]),
                end=_clock(row["endTime"]),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.warning("skipping malformed NHL shift: %r", exc)
            continue
        if shift.end > shift.start:
            shifts.append(shift)
    return shifts


def parse_roster(boxscore: dict[str, Any]) -> dict[int, Skater]:
    """Player id -> Skater for everyone in a boxscore's playerByGameStats
    (forwards, defense and goalies of both teams); malformed entries are logged
    and skipped."""
    roster: dict[int, Skater] = {}
    stats = boxscore.get("playerByGameStats") or {}
    for side in ("awayTeam", "homeTeam"):
        try:
            team = str(boxscore[side]["abbrev"])
            groups = [stats[side].get(group) or () for group in ("forwards", "defense", "goalies")]
        except (KeyError, TypeError, AttributeError) as exc:
            log.warning("skipping malformed NHL boxscore %s: %r", side, exc)
            continue
        for player in (p for group in groups for p in group):
            try:
                skater = Skater(
                    player_id=int(player["playerId"]),
                    name=str(player["name"]["default"]),
                    team=team,
                    position=str(player["position"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                log.warning("skipping malformed NHL boxscore player: %r", exc)
                continue
            roster[skater.player_id] = skater
    return roster


def _in_period(shifts: Iterable[Shift], period: int | None) -> Iterable[Shift]:
    return (s for s in shifts if period is None or s.period == period)


def _teams(roster: dict[int, Skater]) -> list[str]:
    """The roster's team abbrevs, in roster order (away first)."""
    return list(dict.fromkeys(s.team for s in roster.values()))


def skater_toi(
    shifts: Iterable[Shift], roster: dict[int, Skater], period: int | None = None
) -> dict[str, list[tuple[Skater, int]]]:
    """Seconds on ice per skater (goalies left out), per team abbrev of the
    roster (away first); most first, ties by name. `period`: that period only
    (None: the whole game). Players missing from the roster are ignored. A
    second counts once however many of a player's shifts cover it: the API
    repeats some shifts under a new shift number."""
    spans: defaultdict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for shift in _in_period(shifts, period):
        spans[(shift.player_id, shift.period)].append((shift.start, shift.end))
    seconds: Counter[int] = Counter()
    for (player_id, _), player_spans in spans.items():
        covered = 0  # the period clock up to which this player's seconds are counted
        for start, end in sorted(player_spans):
            seconds[player_id] += max(0, end - max(start, covered))
            covered = max(covered, end)
    toi: dict[str, list[tuple[Skater, int]]] = {team: [] for team in _teams(roster)}
    for player_id, total in seconds.items():
        skater = roster.get(player_id)
        if skater is not None and skater.position != GOALIE_POSITION:
            toi[skater.team].append((skater, total))
    for team_toi in toi.values():
        team_toi.sort(key=lambda st: (-st[1], st[0].name, st[0].player_id))
    return toi


def _unit_order(skater: Skater) -> tuple[int, str, int]:
    rank = _POSITION_ORDER.get(skater.position, len(_POSITION_ORDER))
    return (rank, skater.name, skater.player_id)


def _ranked(counts: Counter[frozenset[Skater]]) -> list[tuple[Unit, int]]:
    """Units longest first, ties by their players' names."""
    units = [(tuple(sorted(unit, key=_unit_order)), n) for unit, n in counts.items()]
    units.sort(key=lambda un: (-un[1], [s.name for s in un[0]]))
    return units


def units(shifts: Iterable[Shift], roster: dict[int, Skater], period: int | None = None) -> Units:
    """Forward lines and defence pairs. A team's line gets a second while
    exactly 3 of its forwards (C/L/R) are on the ice, its pair while exactly 2
    of its defencemen are: a power play's 4 forwards or a penalty kill's 2
    forwards credit no line. Counted second by second over each shift's
    [start, end) per period, so periods never mix. `period`: that period only
    (None: the whole game). Players missing from the roster are ignored."""
    on_ice: defaultdict[tuple[int, int], set[Skater]] = defaultdict(set)
    for shift in _in_period(shifts, period):
        skater = roster.get(shift.player_id)
        if skater is None:
            continue
        for second in range(shift.start, shift.end):
            on_ice[(shift.period, second)].add(skater)
    lines: defaultdict[str, Counter[frozenset[Skater]]] = defaultdict(Counter)
    pairs: defaultdict[str, Counter[frozenset[Skater]]] = defaultdict(Counter)
    for skaters in on_ice.values():
        by_team: defaultdict[str, list[Skater]] = defaultdict(list)
        for skater in skaters:
            by_team[skater.team].append(skater)
        for team, team_skaters in by_team.items():
            forwards = frozenset(s for s in team_skaters if s.position in FORWARD_POSITIONS)
            defence = frozenset(s for s in team_skaters if s.position == DEFENCE_POSITION)
            if len(forwards) == 3:
                lines[team][forwards] += 1
            if len(defence) == 2:
                pairs[team][defence] += 1
    teams = _teams(roster)
    return Units(
        lines={team: _ranked(lines[team]) for team in teams},
        pairs={team: _ranked(pairs[team]) for team in teams},
    )


def mmss(seconds: int) -> str:
    """Seconds as "M:SS" (754 -> "12:34")."""
    return f"{seconds // 60}:{seconds % 60:02d}"
