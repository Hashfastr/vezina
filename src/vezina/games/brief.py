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

import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DATA = Path(__file__).parent / "data"
FONT = DATA / "fonts" / "DejaVuSansCondensed.ttf"
BOLD = DATA / "fonts" / "DejaVuSansCondensed-Bold.ttf"
FILENAME = "pregame.png"

WIDTH = 1092
PAD_X = 48  # text inset from the image edges
PAD_Y = 44  # space above the first and below the last section
INK = (255, 255, 255, 255)
MUTED = (255, 255, 255, 185)  # secondary text: table headers, form line
WASH = (215, 218, 224, 70)  # light gray layer over the gradient
SHADE = 0.62  # team colours are darkened so white text stays readable
MAX_LUMA = 62  # ...and light ones darkened further, to at most this luminance
SEPARATOR = (255, 255, 255, 110)
SEP_INSET = 120  # separators stop this far from either edge
SEP_SPACE = 30  # space above and below a separator
MIN_SIZE = 14
TABLE_SIZE = 32  # goalie and skater leader tables share one size
LOGO = 112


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


@cache
def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


def text_width(text: str, path: Path, size: int) -> float:
    return font(path, size).getlength(text)


def largest_size(start: int, fits: Callable[[int], bool]) -> int:
    """Largest size <= `start` at which `fits(size)`; MIN_SIZE if none does."""
    size = start
    while size > MIN_SIZE and not fits(size):
        size -= 1
    return size


def fit_size(texts: Sequence[str], path: Path, size: int, width: float) -> int:
    """Largest size <= `size` (>= MIN_SIZE) at which every text fits `width`."""
    return largest_size(
        size, lambda s: max((text_width(t, path, s) for t in texts), default=0) <= width
    )


def clip(text: str, path: Path, size: int, width: float) -> str:
    """`text`, cut with an ellipsis if it is wider than `width` at `size`."""
    if text_width(text, path, size) <= width:
        return text
    while text and text_width(text + "…", path, size) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _line(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    width: float,
    size: int,
    path: Path = FONT,
    fill: tuple[int, int, int, int] = INK,
) -> int:
    """Draw one fitted line; returns the size used (for line spacing)."""
    size = fit_size([text], path, size, width)
    draw.text(xy, clip(text, path, size, width), font=font(path, size), fill=fill)
    return size


def _table(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    width: float,
    rows: Sequence[Sequence[str]],
    size: int,
    header: bool = True,
    gap: int = 16,
) -> float:
    """Left-aligned columns sized to their widest cell; the header row is bold.
    Shrinks the font until the whole table fits `width`. Returns the bottom y."""
    if not rows:
        return y
    cols = len(rows[0])

    def widths(s: int) -> list[float]:
        return [
            max(
                text_width(r[c], BOLD if header and i == 0 else FONT, s) for i, r in enumerate(rows)
            )
            for c in range(cols)
        ]

    size = largest_size(size, lambda s: sum(widths(s)) + gap * (cols - 1) <= width)
    col_w = widths(size)
    spare = max(0.0, width - sum(col_w) - gap * (cols - 1))
    extra = min(spare / max(cols - 1, 1), size * 1.5)  # some air, not a spread-out table
    step = size * 1.45
    for i, row in enumerate(rows):
        path = BOLD if header and i == 0 else FONT
        cx = x
        for c, cell in enumerate(row):
            avail = col_w[c] if c < cols - 1 else width - (cx - x)
            draw.text(
                (cx, y),
                clip(cell, path, size, avail),
                font=font(path, size),
                fill=MUTED if header and i == 0 else INK,
            )
            cx += col_w[c] + gap + extra
        y += step
    return y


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


def _leaders(draw: ImageDraw.ImageDraw, brief: Brief, y: float) -> float:
    left, width = PAD_X, WIDTH - 2 * PAD_X
    if not brief.leaders:
        return y + _line(draw, (left, y), "No leaders yet", width, 28, fill=MUTED) * 1.3
    y += _line(draw, (left, y), brief.leaders_title, width, 36, BOLD) * 1.6
    rows = [("", brief.away.abbrev, brief.home.abbrev), *brief.leaders]
    return _table(draw, left, y, width, rows, TABLE_SIZE)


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


def shade(color: tuple[int, int, int]) -> tuple[int, int, int]:
    """`color` darkened until its luminance is at most MAX_LUMA, so white text
    reads on light team colours (gold, silver) as well as on dark ones."""
    r, g, b = color
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    k = min(SHADE, MAX_LUMA / luma) if luma else SHADE
    return int(r * k), int(g * k), int(b * k)


def background(
    top: tuple[int, int, int], bottom: tuple[int, int, int], height: int, width: int = WIDTH
) -> Image.Image:
    """Vertical gradient `top` -> `bottom` (shaded) under a light gray wash."""
    (r1, g1, b1), (r2, g2, b2) = shade(top), shade(bottom)
    column = Image.new("RGBA", (1, height))
    for row in range(height):
        t = row / max(height - 1, 1)
        column.putpixel(
            (0, row),
            (round(r1 + (r2 - r1) * t), round(g1 + (g2 - g1) * t), round(b1 + (b2 - b1) * t), 255),
        )
    image = column.resize((width, height))
    image.alpha_composite(Image.new("RGBA", (width, height), WASH))
    return image


def render(brief: Brief) -> bytes:
    """The brief as PNG bytes."""
    layer = Image.new("RGBA", (WIDTH, 4000), (0, 0, 0, 0))  # text, cropped later
    draw = ImageDraw.Draw(layer)
    sections = [
        lambda y: _team(draw, layer, brief.home, y),
        lambda y: _leaders(draw, brief, y),
        lambda y: _team(draw, layer, brief.away, y),
    ]
    if brief.watch or brief.out_of_market:
        sections.append(lambda y: _watch(draw, brief, y))
    separators: list[float] = []
    y: float = PAD_Y
    for i, section in enumerate(sections):
        if i:
            separators.append(y + SEP_SPACE)
            y += 2 * SEP_SPACE
        y = section(y)
    height = int(y) + PAD_Y
    image = background(brief.home.color, brief.away.color, height)
    # sections are left-aligned to each other; the block as a whole is centred
    text = layer.crop((0, 0, WIDTH, height))
    box = text.getbbox()
    shift = 0 if box is None else (WIDTH - (box[2] - box[0])) // 2 - box[0]
    if shift >= 0:
        image.alpha_composite(text, (shift, 0))
    else:
        image.alpha_composite(text.crop((-shift, 0, WIDTH, height)))
    rules = Image.new("RGBA", image.size, (0, 0, 0, 0))  # composited, so they stay translucent
    for sy in separators:
        ImageDraw.Draw(rules).line((SEP_INSET, sy, WIDTH - SEP_INSET, sy), fill=SEPARATOR, width=2)
    image.alpha_composite(rules)
    out = io.BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()
