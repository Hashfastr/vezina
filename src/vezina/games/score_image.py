"""/score drawn as an image, in the pre-game image's style (pure: data in, PNG bytes out).

Light text on the pre-game image's gradient (games.card.background: the home
team's colour at the top, the away team's at the bottom, under a light wash).
Sections, top to bottom, separated by thin inset lines:

    header     away logo · the score ("@" before puck drop) · home logo
    status     where the game is ("2nd · 12:34 remaining", "Final/OT"), then shots
    goals      one row per goal, in the order scored: period and time, team,
               scorer (season total) and strength, the running score (away-home)
               at the right; its assists on a line below
    shootout   each team's shooters, side by side (only when there was one)

Nothing wraps: a line shrinks to fit (games.card.fit_size) and is cut with an
ellipsis if it still doesn't. The image is as tall as its content.

`score_card` reads what the image shows off the play-by-play; `render` draws it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw

from vezina.games.card import (
    BOLD,
    FONT,
    INK,
    INVITE_ROOM,
    MUTED,
    NO_INVITE,
    PAD_X,
    WIDTH,
    Invite,
    Part,
    TeamLogo,
    centred,
    centred_rich,
    clip,
    compose,
    draw_rich,
    fit_size,
    font,
    heading,
    largest_size,
    paste_logo,
    rich_width,
    widest,
)
from vezina.games.events import Goal, shootout, tracked
from vezina.games.live_render import period_label, status_line
from vezina.games.schedule_view import eastern_text
from vezina.nhl.models import FINAL_STATES, LIVE_STATES, PlayByPlay
from vezina.nhl.teams import BY_ABBREV

FILENAME = "score.png"
GRAY = (0x55, 0x55, 0x55)  # a team the bot doesn't know (an all-star side)
DASH = "\N{EN DASH}"  # between two numbers drawn large (the score, shots)

SCORE_SIZE = 104  # the big score between the logos
ABBREV_SIZE = 40  # a team's abbreviation, where its logo is missing
HEADER_LOGO = 170  # the square each header logo fills (its margin trimmed)
STATUS_SIZE = 36
SHOTS_SIZE = 28
ROW_SIZE = 30  # a goal's row, a shooter's line
ASSIST_SIZE = 25
GAP = 22  # between a goal row's columns
LOGO_SCALE = 1.5  # a team logo in a goal row, against the row's font size
SCORER_ROOM = 320  # the least width a goal row keeps for its scorer before shrinking


@dataclass(frozen=True)
class Side:
    """One team in the header."""

    abbrev: str
    name: str
    color: tuple[int, int, int]
    score: int
    shots: int
    logo: Path | None = None


@dataclass(frozen=True)
class GoalRow:
    when: str  # "2nd 12:34"; "12:34" in a one-period list
    team: str  # "EDM"
    scorer: str  # "Connor McDavid (12) · PP"
    assists: str  # "Leon Draisaitl, Evan Bouchard" or "Unassisted"
    score: str  # the running score, away-home: "1 - 0"


@dataclass(frozen=True)
class ShootoutColumn:
    team: str  # "EDM"
    tally: str  # goals/attempts: "1/3"
    shots: tuple[tuple[str, bool], ...]  # ("Connor McDavid · saved", scored?)
    logo: Path | None = None  # the team's, shown in place of its abbreviation

    @property
    def heading(self) -> str:
        return f"{self.team} · {self.tally}"


@dataclass(frozen=True)
class ScoreCard:
    """Everything the image shows. Frozen and hashable: the same card draws the
    same image (cogs.live keeps the last one per game)."""

    away: Side
    home: Side
    status: str
    shots: bool  # live or final: the shots line is shown
    goals: tuple[GoalRow, ...] = ()
    shootout: tuple[ShootoutColumn, ...] = ()

    @property
    def scoreline(self) -> str:
        return f"{self.away.abbrev} {self.away.score} - {self.home.score} {self.home.abbrev}"


def _side(abbrev: str, score: int, shots: int, logos: Path | None) -> Side:
    team = BY_ABBREV.get(abbrev)
    return Side(
        abbrev=abbrev,
        name=team.name if team else abbrev,
        color=team.rgb if team else GRAY,
        score=score,
        shots=shots,
        logo=logos / f"{abbrev}.png" if logos is not None else None,
    )


def plain_status(pbp: PlayByPlay) -> str:
    """live_render.status_line without Discord markup (an image can't show a
    Discord timestamp): before puck drop, the start in Eastern time."""
    if pbp.state in LIVE_STATES | FINAL_STATES and (pbp.clock or pbp.state in FINAL_STATES):
        return status_line(pbp)
    if pbp.start_utc is None:
        return "Not started"
    return f"Not started · puck drop {eastern_text(pbp.start_utc)}"


def _goal_row(goal: Goal, with_period: bool = True) -> GoalRow:
    total = f" ({goal.scorer_total})" if goal.scorer_total else ""
    strength = "" if goal.strength == "EV" else f" · {goal.strength}"
    return GoalRow(
        when=f"{period_label(goal.period, goal.period_type)} {goal.time}"
        if with_period
        else goal.time,
        team=goal.team,
        scorer=f"{goal.scorer}{total}{strength}",
        assists=", ".join(goal.assists) or "Unassisted",
        score=f"{goal.score.away_goals} - {goal.score.home_goals}",
    )


def score_card(pbp: PlayByPlay, logos: Path | None = None) -> ScoreCard:
    """What /score shows, from the play-by-play: the goals in the order scored
    (by the running score: each goal adds one, as live_render.score_embed), and
    the shootout's shooters. `logos` holds {ABBR}.png team logos."""
    attempts = shootout(pbp)
    columns = []
    away = _side(pbp.away.abbrev, pbp.away.score, pbp.away.sog, logos)
    home = _side(pbp.home.abbrev, pbp.home.score, pbp.home.sog, logos)
    if attempts:
        for team, side in ((pbp.away.abbrev, away), (pbp.home.abbrev, home)):
            mine = [a for a in attempts if a.team == team]
            scored = sum(a.scored for a in mine)
            shots = tuple(
                (f"{a.shooter} · {'goal' if a.scored else a.outcome}", a.scored) for a in mine
            )
            columns.append(ShootoutColumn(team, f"{scored}/{len(mine)}", shots, side.logo))
    return ScoreCard(
        away=away,
        home=home,
        status=plain_status(pbp),
        shots=pbp.state in LIVE_STATES | FINAL_STATES,
        goals=goal_rows(pbp),
        shootout=tuple(columns),
    )


def goal_rows(pbp: PlayByPlay, period: int | None = None) -> tuple[GoalRow, ...]:
    """The goals in the order scored (by the running score: each goal adds one,
    as live_render.score_embed); only `period`'s when given, and then each
    row's time without the period (they are all in it)."""
    goals = [
        e for e in tracked(pbp) if isinstance(e, Goal) and (period is None or e.period == period)
    ]
    goals.sort(key=lambda g: g.score.away_goals + g.score.home_goals)
    return tuple(_goal_row(g, with_period=period is None) for g in goals)


def alt_text(card: ScoreCard) -> str:
    """The image's alt text (screen readers): the scoreline, where the game is,
    and how many goals it lists. Discord allows 1024 characters."""
    goals = len(card.goals)
    listed = "no goals yet" if not goals else f"{goals} goal{'s' if goals != 1 else ''} listed"
    return f"{card.scoreline}, {card.status}; {listed}"[:1024]


# ---- drawing ----------------------------------------------------------------------


def header(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    card: ScoreCard,
    y: float,
    width: int = WIDTH,
) -> float:
    """Logos at either edge (of a `width` wide layer), the score between them.
    A team without a logo file (an all-star side) gets its abbreviation in
    the logo's place."""
    away_x, home_x = PAD_X, width - PAD_X - HEADER_LOGO
    for side, x in ((card.away, away_x), (card.home, home_x)):
        if not paste_logo(layer, side.logo, x, int(y), HEADER_LOGO, trim=True):
            size = fit_size([side.abbrev], BOLD, ABBREV_SIZE, HEADER_LOGO)
            middle = (x + HEADER_LOGO / 2, y + HEADER_LOGO / 2)
            draw.text(middle, side.abbrev, font=font(BOLD, size), fill=INK, anchor="mm")
    room = home_x - (away_x + HEADER_LOGO) - 2 * 24
    # before puck drop there is no score yet: away @ home
    score = f"{card.away.score} {DASH} {card.home.score}" if card.shots else "@"
    size = fit_size([score], BOLD, SCORE_SIZE, room)
    middle = (width / 2, y + HEADER_LOGO / 2)
    draw.text(middle, score, font=font(BOLD, size), fill=INK, anchor="mm")
    return y + HEADER_LOGO


def team_logo(side: Side) -> TeamLogo:
    return TeamLogo(side.abbrev, side.logo)


def team_logos(away: Side, home: Side) -> dict[str, Path | None]:
    """Team abbrev -> logo file, for goals_section."""
    return {away.abbrev: away.logo, home.abbrev: home.logo}


def shots_line(away: Side, home: Side) -> list[Part]:
    """The shots line, each team by its logo: 'Shots  [EDM] 15 - 36 [CAR]'."""
    return ["Shots   ", team_logo(away), f"  {away.shots} {DASH} {home.shots}  ", team_logo(home)]


def status(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    card: ScoreCard,
    y: float,
    width: int = WIDTH,
) -> float:
    room = width - 2 * PAD_X
    y += centred(draw, width / 2, y, card.status, room, STATUS_SIZE) * 1.35
    if card.shots:
        line = shots_line(card.away, card.home)
        y += centred_rich(draw, layer, width / 2, y, line, room, SHOTS_SIZE, fill=MUTED) * 1.45
    return y


def goals_section(
    draw: ImageDraw.ImageDraw,
    goals: Sequence[GoalRow],
    y: float,
    title: str = "Goals",
    empty: str = "No goals yet",
    *,
    x: float = PAD_X,
    width: float = WIDTH - 2 * PAD_X,
    layer: Image.Image | None = None,
    logos: Mapping[str, Path | None] | None = None,
) -> float:
    """The goals, one row each: when | team | scorer, assists below | score,
    in the `width` from `x`. With `layer` and `logos` (team abbrev -> logo
    file), each team is shown by its logo (its abbreviation if it has none)."""
    left = x
    y = heading(draw, y, title, x)
    if not goals:
        draw.text((left, y), empty, font=font(FONT, ROW_SIZE), fill=MUTED)
        return y + ROW_SIZE * 1.3
    with_logos = layer is not None and logos is not None

    def team_width(s: int) -> float:
        words = widest([g.team for g in goals], BOLD, s)
        return max(words, s * LOGO_SCALE) if with_logos else words

    def columns(s: int) -> tuple[float, float, float]:
        return (
            widest([g.when for g in goals], FONT, s),
            team_width(s),
            widest([g.score for g in goals], BOLD, s),
        )

    size = largest_size(ROW_SIZE, lambda s: sum(columns(s)) + 3 * GAP + SCORER_ROOM <= width)
    when_w, team_w, score_w = columns(size)
    scorer_x = left + when_w + GAP + team_w + GAP
    scorer_w = left + width - score_w - GAP - scorer_x
    assist = min(ASSIST_SIZE, size)
    box = round(size * LOGO_SCALE)  # a logo's square: a little over the text's height
    for goal in goals:
        draw.text((left, y), goal.when, font=font(FONT, size), fill=MUTED)
        team_x = left + when_w + GAP
        logo = logos.get(goal.team) if logos is not None else None
        top = int(y + size * 0.55 - box / 2)  # centred on the row's text
        if not (
            with_logos
            and layer is not None
            and paste_logo(layer, logo, int(team_x), top, box, trim=True)
        ):
            draw.text((team_x, y), goal.team, font=font(BOLD, size), fill=INK)
        scorer = clip(goal.scorer, FONT, size, scorer_w)
        draw.text((scorer_x, y), scorer, font=font(FONT, size), fill=INK)
        draw.text((left + width, y), goal.score, font=font(BOLD, size), fill=INK, anchor="ra")
        y += size * 1.25
        assists = clip(goal.assists, FONT, assist, scorer_w)
        draw.text((scorer_x, y), assists, font=font(FONT, assist), fill=MUTED)
        y += assist * 1.55
    return y


def shootout_section(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    columns: Sequence[ShootoutColumn],
    y: float,
) -> float:
    """Each team's shooters in its own column, under its logo and tally:
    scored in white, the rest muted."""
    y = heading(draw, y, "Shootout")
    col_gap = 48
    col_w = (WIDTH - 2 * PAD_X - col_gap * (len(columns) - 1)) / max(len(columns), 1)
    lines = [t for c in columns for t, _ in c.shots]
    heads = [[TeamLogo(c.team, c.logo), f"  {c.tally}"] for c in columns]
    size = largest_size(ROW_SIZE, lambda s: all(rich_width(h, BOLD, s) <= col_w for h in heads))
    shot = fit_size(lines, FONT, min(ROW_SIZE, size), col_w) if lines else size
    bottom = y
    for i, (column, head) in enumerate(zip(columns, heads, strict=True)):
        x, cy = PAD_X + i * (col_w + col_gap), y
        draw_rich(draw, layer, (x, cy), head, size, BOLD)
        cy += size * 1.7
        for text, scored in column.shots or (("No attempts", False),):
            fill = INK if scored else MUTED
            draw.text((x, cy), clip(text, FONT, shot, col_w), font=font(FONT, shot), fill=fill)
            cy += shot * 1.35
        bottom = max(bottom, cy)
    return bottom


def canvas_height(card: ScoreCard) -> int:
    """A height the content can't exceed (it is cropped to fit afterwards)."""
    shooters = max((len(c.shots) for c in card.shootout), default=0)
    return 900 + 120 * len(card.goals) + 60 * shooters


def render(card: ScoreCard, invite: Invite = NO_INVITE) -> bytes:
    """The score card as PNG bytes."""
    sections = [
        lambda draw, layer, y: header(draw, layer, card, y),
        lambda draw, layer, y: status(draw, layer, card, y),
        lambda draw, layer, y: goals_section(
            draw, card.goals, y, layer=layer, logos=team_logos(card.away, card.home)
        ),
    ]
    if card.shootout:
        sections.append(lambda draw, layer, y: shootout_section(draw, layer, card.shootout, y))
    canvas = canvas_height(card) + INVITE_ROOM
    return compose(sections, card.home.color, card.away.color, canvas, invite=invite)
