"""Pre-game brief image (pure: data in, PNG bytes out).

Light text on a gradient from the home team's colour (top) to the away team's
(bottom), softened by a light gray wash. Sections, top to bottom, separated by
thin inset lines:

    home team        logo, name, record, goalies table
    skater leaders   table (away | home columns)
    away team        logo, name, record, goalies table
    where to watch   the game's broadcasts | out-of-market streams

Nothing wraps: every line and table is drawn at the largest font size (up to
its nominal size) whose width fits its box, and a line that still doesn't fit
at the minimum size is cut with an ellipsis. The image is as tall as its content.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw

# the drawing primitives live in games.card; re-exported here for the images
# that still import them from the brief
from vezina.games.card import (
    BOLD,
    DATA,
    FONT,
    INK,
    LOGO,
    MAX_LUMA,
    MIN_SIZE,
    MUTED,
    NO_INVITE,
    PAD_X,
    PAD_Y,
    SEP_INSET,
    SEP_SPACE,
    SEPARATOR,
    SHADE,
    TABLE_SIZE,
    WASH,
    WIDTH,
    Invite,
    background,
    clip,
    compose,
    fit_size,
    font,
    largest_size,
    shade,
    text_width,
)
from vezina.games.card import line as _line
from vezina.games.card import table as _table

__all__ = [
    "BOLD",
    "DATA",
    "FONT",
    "INK",
    "LOGO",
    "MAX_LUMA",
    "MIN_SIZE",
    "MUTED",
    "PAD_X",
    "PAD_Y",
    "SEPARATOR",
    "SEP_INSET",
    "SEP_SPACE",
    "SHADE",
    "TABLE_SIZE",
    "WASH",
    "WIDTH",
    "Brief",
    "TeamBrief",
    "background",
    "clip",
    "fit_size",
    "font",
    "largest_size",
    "render",
    "shade",
    "text_width",
]

FILENAME = "pregame.png"


@dataclass(frozen=True)
class TeamBrief:
    abbrev: str
    name: str
    color: tuple[int, int, int]
    record: str  # "13-8-1 · 27 pts" or "No standings yet"
    form: str  # "L10 6-3-1 · Streak W2" or ""
    goalies: Sequence[tuple[str, str, str, str]] = ()  # name, record, GAA, SV%
    logo: Path | None = None


@dataclass(frozen=True)
class Brief:
    away: TeamBrief
    home: TeamBrief
    leaders_title: str = "Skater leaders"
    leaders: Sequence[tuple[str, str, str]] = ()  # category, away, home
    watch: Sequence[str] = field(default_factory=tuple)  # this game's broadcasts
    out_of_market: Sequence[str] = field(default_factory=tuple)  # streams, shown to the right


def _team(draw: ImageDraw.ImageDraw, layer: Image.Image, team: TeamBrief, y: float) -> float:
    """Logo, name, record and form, then the goalie table; returns the bottom y."""
    left, right = PAD_X, WIDTH - PAD_X
    text_x = left
    if team.logo is not None and team.logo.is_file():
        logo = Image.open(team.logo).convert("RGBA").resize((LOGO, LOGO))
        layer.alpha_composite(logo, (left, int(y)))
        text_x = left + LOGO + 24
    width = right - text_x
    top = y
    y += _line(draw, (text_x, y), team.name, width, 46, BOLD) * 1.25
    y += _line(draw, (text_x, y), team.record, width, 34) * 1.3
    if team.form:
        y += _line(draw, (text_x, y), team.form, width, 30, fill=MUTED) * 1.3
    y = max(y, top + LOGO) + 14
    if team.goalies:
        rows = [("Goalie", "Record", "GAA", "SV%"), *team.goalies]
        y = _table(draw, left, y, right - left, rows, TABLE_SIZE)
    return y


def _leaders(draw: ImageDraw.ImageDraw, layer: Image.Image, brief: Brief, y: float) -> float:
    """The leaders table, its away and home columns headed by the teams' logos."""
    left, width = PAD_X, WIDTH - 2 * PAD_X
    if not brief.leaders:
        return y + _line(draw, (left, y), "No leaders yet", width, 28, fill=MUTED) * 1.3
    y += _line(draw, (left, y), brief.leaders_title, width, 36, BOLD) * 1.6
    rows = [("", brief.away.abbrev, brief.home.abbrev), *brief.leaders]
    logos = (None, brief.away.logo, brief.home.logo)
    return _table(draw, left, y, width, rows, TABLE_SIZE, layer=layer, header_logos=logos)


def _watch(draw: ImageDraw.ImageDraw, brief: Brief, y: float) -> float:
    """The game's broadcasts, and out-of-market streams just to their right."""
    left, right = PAD_X, WIDTH - PAD_X
    columns = [["Where to watch", *(brief.watch or ["No listed broadcasts"])]]
    if brief.out_of_market:
        columns.append(["Out of market", *brief.out_of_market])
    col_gap = 80  # space between the columns (~an inch on a desktop screen)
    avail = right - left - col_gap * (len(columns) - 1)

    def natural(s: int) -> list[float]:
        return [
            max(text_width(t, BOLD if i == 0 else FONT, s) for i, t in enumerate(lines))
            for lines in columns
        ]

    # one size for both columns, shrunk until they fit side by side
    size = largest_size(28, lambda s: sum(natural(s)) <= avail)
    widths = natural(size)
    if sum(widths) > avail:  # still too wide at MIN_SIZE: split the room evenly
        widths = [avail / len(columns)] * len(columns)
    xs = [left, left + widths[0] + col_gap][: len(columns)]
    step = size * 1.3
    for c, lines in enumerate(columns):
        cy = y
        for i, text in enumerate(lines):
            path = BOLD if i == 0 else FONT
            draw.text(
                (xs[c], cy), clip(text, path, size, widths[c]), font=font(path, size), fill=INK
            )
            cy += step
    return y + step * max(len(lines) for lines in columns)


def render(brief: Brief, invite: Invite = NO_INVITE) -> bytes:
    """The brief as PNG bytes."""
    sections = [
        lambda draw, layer, y: _team(draw, layer, brief.home, y),
        lambda draw, layer, y: _leaders(draw, layer, brief, y),
        lambda draw, layer, y: _team(draw, layer, brief.away, y),
    ]
    if brief.watch or brief.out_of_market:
        sections.append(lambda draw, layer, y: _watch(draw, brief, y))
    return compose(sections, brief.home.color, brief.away.color, centre=True, invite=invite)
