"""End-of-period card, in the pre-game image's style (pure: data in, PNG bytes out).

Posted with the "End of 2nd" message (cogs.live). Sections, top to bottom,
separated by thin inset lines (games.card):

    header     away logo · the score · home logo (games.score_image.header)
    status     "End of 2nd", game shots, and when the next period starts
    goals      the goals scored in that period (games.score_image.goals_section)
    time on ice  away | home columns: the period's top 3 forward lines and
               top 2 defence pairs by time together
               (nhl.toi, from the NHL's shift charts)

The shift charts lag the game: right after the period ends the last shifts may
be missing, so `shifts_complete` says whether the period's shifts reach its end;
until they do the card shows a note in place of the ice time section.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw

from vezina.games.card import (
    INK,
    INVITE_ROOM,
    MUTED,
    NO_INVITE,
    PAD_X,
    WIDTH,
    Group,
    Invite,
    centred,
    centred_rich,
    compose,
    heading,
    team_columns,
)
from vezina.games.events import PeriodEnd
from vezina.games.lifecycle import EASTERN
from vezina.games.live_render import period_label
from vezina.games.score_image import (
    DASH,
    SHOTS_SIZE,
    STATUS_SIZE,
    GoalRow,
    ScoreCard,
    goal_rows,
    goals_section,
    header,
    score_card,
    shots_line,
    team_logos,
)
from vezina.nhl.models import PlayByPlay, parse_clock
from vezina.nhl.toi import Shift, Skater, Unit, mmss, units

FILENAME = "period.png"
TOP_LINES = 3
TOP_PAIRS = 2
REGULATION = 3  # periods; later ones are overtime
PERIOD_SECONDS = 20 * 60
END_SLACK = 5  # seconds: a period's shifts "reach its end" within this
WAITING = "Waiting for the NHL's shift data"
NOTE_SIZE = 28


@dataclass(frozen=True)
class TeamIce:
    """One team's column of the ice time section: (text, "M:SS") rows."""

    abbrev: str
    lines: tuple[tuple[str, str], ...] = ()
    pairs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PeriodCard:
    """Everything the card shows. Frozen and hashable: cogs.live redraws and
    edits the post only when it changes."""

    score: ScoreCard  # the header's logos, score and shots
    label: str  # "2nd", "OT"
    goals: tuple[GoalRow, ...]
    next_start: str  # "3rd period starts around 8:42 PM ET", or ""
    ice: tuple[TeamIce, TeamIce] | None  # away, home; None while the shifts lag

    @property
    def title(self) -> str:
        return f"End of {self.label}"


def last_name(name: str) -> str:
    """'D. Mercer' -> 'Mercer' (a unit's names are read at a glance)."""
    first, _, rest = name.partition(". ")
    return rest if rest and len(first) <= 2 else name


def unit_text(unit: Unit) -> str:
    return f" {DASH} ".join(last_name(s.name) for s in unit)


def team_ice(
    abbrev: str,
    lines: Sequence[tuple[Unit, int]],
    pairs: Sequence[tuple[Unit, int]],
) -> TeamIce:
    return TeamIce(
        abbrev=abbrev,
        lines=tuple((unit_text(u), mmss(t)) for u, t in lines[:TOP_LINES]),
        pairs=tuple((unit_text(u), mmss(t)) for u, t in pairs[:TOP_PAIRS]),
    )


def period_seconds(pbp: PlayByPlay, period: int) -> int:
    """How long `period` ran: its period-end play's time (an overtime can end
    early on a goal), else a regulation period's 20 minutes."""
    for play in reversed(pbp.plays):
        if play.period == period and play.type in ("period-end", "game-end"):
            seconds = parse_clock(play.time_in_period)
            if seconds:
                return seconds
    return PERIOD_SECONDS


def shifts_complete(
    shifts: Sequence[Shift], teams: Sequence[str], period: int, length: int
) -> bool:
    """Whether every team's shifts in `period` reach its end (the shift charts
    publish a shift once it is over, with a lag)."""
    ends: dict[str, int] = {}
    for s in shifts:
        if s.period == period:
            ends[s.team] = max(ends.get(s.team, 0), s.end)
    return all(ends.get(t, 0) >= length - END_SLACK for t in teams)


def next_start(pbp: PlayByPlay, period: int, now: datetime) -> str:
    """When the next period starts, from the intermission clock; "" when the
    feed isn't in that intermission (the game is over, or there is none)."""
    clock = pbp.clock
    if clock is None or not clock.in_intermission or clock.period != period:
        return ""
    left = parse_clock(clock.time_remaining)
    if left is None:
        return ""
    nxt = period + 1
    label = period_label(nxt, "REG" if nxt <= REGULATION else "OT")
    what = "Overtime" if label == "OT" else f"{label} period"
    when = (now + timedelta(seconds=left)).astimezone(EASTERN)
    return f"{what} starts around {when.strftime('%I:%M %p').lstrip('0')} ET"


def period_card(
    pbp: PlayByPlay,
    event: PeriodEnd,
    now: datetime,
    shifts: Sequence[Shift] | None = None,
    roster: dict[int, Skater] | None = None,
    logos: Path | None = None,
) -> PeriodCard:
    """The card for the end of `event`'s period. Ice time is shown once the
    period's `shifts` are complete (and the boxscore `roster` is known)."""
    teams = (pbp.away.abbrev, pbp.home.abbrev)
    ice = None
    period = event.period
    length = period_seconds(pbp, period)
    if shifts is not None and roster and shifts_complete(shifts, teams, period, length):
        found = units(shifts, roster, period)
        away, home = (team_ice(t, found.lines.get(t, []), found.pairs.get(t, [])) for t in teams)
        ice = (away, home)
    score = score_card(pbp, logos)
    # the score as the period ended (the feed may be further on by now)
    score = replace(
        score,
        away=replace(score.away, score=event.score.away_goals),
        home=replace(score.home, score=event.score.home_goals),
    )
    return PeriodCard(
        score=score,
        label=period_label(period, event.period_type),
        goals=goal_rows(pbp, period),
        next_start=next_start(pbp, period, now),
        ice=ice,
    )


def alt_text(card: PeriodCard) -> str:
    goals = len(card.goals)
    scored = "no goals" if not goals else f"{goals} goal{'s' if goals != 1 else ''}"
    parts = [f"{card.title}: {card.score.scoreline}", f"{scored} in the {card.label}"]
    if card.next_start:
        parts.append(card.next_start)
    if card.ice is not None:
        parts.append("top lines and pairs by time on ice")
    return "; ".join(parts)[:1024]


# ---- drawing ----------------------------------------------------------------------


def _status(draw: ImageDraw.ImageDraw, layer: Image.Image, card: PeriodCard, y: float) -> float:
    width = WIDTH - 2 * PAD_X
    y += centred(draw, WIDTH / 2, y, card.title, width, STATUS_SIZE) * 1.35
    shots = shots_line(card.score.away, card.score.home)
    y += centred_rich(draw, layer, WIDTH / 2, y, shots, width, SHOTS_SIZE, fill=MUTED) * 1.45
    if card.next_start:
        y += centred(draw, WIDTH / 2, y, card.next_start, width, SHOTS_SIZE, fill=INK) * 1.3
    return y


def _ice(draw: ImageDraw.ImageDraw, layer: Image.Image, card: PeriodCard, y: float) -> float:
    y = heading(draw, y, "Time on Ice")
    if card.ice is None:
        width = WIDTH - 2 * PAD_X
        return y + centred(draw, WIDTH / 2, y, WAITING, width, NOTE_SIZE, fill=MUTED) * 1.3
    away, home = card.ice
    groups: list[Group] = [
        ("Forward lines", away.lines, home.lines),
        ("Defence pairs", away.pairs, home.pairs),
    ]
    logos = (card.score.away.logo, card.score.home.logo)
    return team_columns(draw, y, (away.abbrev, home.abbrev), groups, layer=layer, logos=logos)


def render(card: PeriodCard, invite: Invite = NO_INVITE) -> bytes:
    """The card as PNG bytes."""

    def top(draw: ImageDraw.ImageDraw, layer: Image.Image, y: float) -> float:
        return header(draw, layer, card.score, y)

    sections = [
        top,
        lambda draw, layer, y: _status(draw, layer, card, y),
        lambda draw, layer, y: goals_section(
            draw,
            card.goals,
            y,
            "Goals",
            "No goals this period",
            layer=layer,
            logos=team_logos(card.score.away, card.score.home),
        ),
        lambda draw, layer, y: _ice(draw, layer, card, y),
    ]
    canvas = 1800 + 120 * len(card.goals) + INVITE_ROOM
    home, away = card.score.home.color, card.score.away.color
    return compose(sections, home, away, canvas, invite=invite)
