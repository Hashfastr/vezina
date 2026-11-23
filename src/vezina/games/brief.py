"""Pre-game brief drawn on the background image (pure: data in, PNG bytes out).

Layout, top to bottom (1132 x 1259 background):

    away panel       logo, name, record, goalies table
    leaders panel    skater leaders table (away | home columns)
    home panel       logo, name, record, goalies table
    watch panel      where to watch | out-of-market streams

Nothing wraps: every line and table is drawn at the largest font size (up to
its nominal size) whose width fits its box, and a line that still doesn't fit
at the minimum size is cut with an ellipsis.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DATA = Path(__file__).parent / "data"
BACKGROUND = DATA / "rink.png"
FONT = DATA / "fonts" / "DejaVuSansCondensed.ttf"
BOLD = DATA / "fonts" / "DejaVuSansCondensed-Bold.ttf"
FILENAME = "pregame.png"

INK = (24, 28, 36, 255)
BORDER = 20  # background left around the panels after cropping
TOP = 108  # first panel; the image is cropped to the panels
TEAM_HEIGHT = 307
GAP = 16  # between panels
MUTED = (90, 98, 112, 255)
PANEL = (255, 255, 255, 228)
MIN_SIZE = 14
TABLE_SIZE = 32  # goalie and skater leader tables share one size
MARGIN = 40  # panels span the full image width, past the boards
PAD = 18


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


def fit_size(texts: Sequence[str], path: Path, size: int, width: float) -> int:
    """Largest size <= `size` (>= MIN_SIZE) at which every text fits `width`."""
    while size > MIN_SIZE and max((text_width(t, path, size) for t in texts), default=0) > width:
        size -= 1
    return size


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

    while size > MIN_SIZE and sum(widths(size)) + gap * (cols - 1) > width:
        size -= 1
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


def _panel(base: Image.Image, top: int, bottom: int, accent: tuple[int, int, int] | None) -> None:
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    box = (MARGIN, top, base.width - MARGIN, bottom)
    draw.rounded_rectangle(box, radius=18, fill=PANEL)
    if accent is not None:
        draw.rounded_rectangle((MARGIN, top, MARGIN + 10, bottom), radius=5, fill=(*accent, 255))
    base.alpha_composite(layer)


def _team(base: Image.Image, team: TeamBrief, top: int, bottom: int) -> None:
    _panel(base, top, bottom, team.color)
    draw = ImageDraw.Draw(base)
    left, right = MARGIN + PAD + 12, base.width - MARGIN - PAD
    logo_size = 112
    text_x = left
    if team.logo is not None and team.logo.is_file():
        logo = Image.open(team.logo).convert("RGBA").resize((logo_size, logo_size))
        base.alpha_composite(logo, (left, top + PAD))
        text_x = left + logo_size + PAD
    width = right - text_x
    y = top + PAD
    y += _line(draw, (text_x, y), team.name, width, 46, BOLD) * 1.25
    y += _line(draw, (text_x, y), team.record, width, 34) * 1.3
    if team.form:
        y += _line(draw, (text_x, y), team.form, width, 30, fill=MUTED) * 1.3
    y = max(y + 10, top + PAD + logo_size + 14)
    if team.goalies:
        rows = [("Goalie", "Record", "GAA", "SV%"), *team.goalies]
        _table(draw, left, y, right - left, rows, TABLE_SIZE)


def _centred(
    base: Image.Image,
    top: int,
    bottom: int,
    paint: Callable[[ImageDraw.ImageDraw], None],
    horizontal: bool = True,
) -> None:
    """Paint on a scratch layer, then place the painted pixels (their ink, not the
    font's line box) vertically centred between `top` and `bottom`, and also
    horizontally centred unless `horizontal` is False (x is then kept as drawn)."""
    layer = Image.new("RGBA", (base.width, bottom - top), (0, 0, 0, 0))
    paint(ImageDraw.Draw(layer))
    box = layer.getbbox()
    if box is None:
        return
    ink = layer.crop(box)
    x = (base.width - ink.width) // 2 if horizontal else box[0]
    base.alpha_composite(ink, (x, top + (bottom - top - ink.height) // 2))


def _ink_height(base: Image.Image, paint: Callable[[ImageDraw.ImageDraw], None]) -> int:
    """Height of what `paint` draws (scratch layer as tall as the background)."""
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    paint(ImageDraw.Draw(layer))
    box = layer.getbbox()
    return box[3] - box[1] if box else 0


def render(brief: Brief) -> bytes:
    """The brief as PNG bytes."""
    base = Image.open(BACKGROUND).convert("RGBA")
    w = base.width
    left, right = MARGIN + PAD, w - MARGIN - PAD
    # panels stack top to bottom; the leaders and watch panels fit their content
    _team(base, brief.away, TOP, TOP + TEAM_HEIGHT)
    top = TOP + TEAM_HEIGHT + GAP

    def leaders(d: ImageDraw.ImageDraw) -> None:
        if not brief.leaders:
            _line(d, (left, 0), "No leaders yet", right - left, 26, fill=MUTED)
            return
        size = _line(d, (left, 0), brief.leaders_title, right - left, 36, BOLD)
        rows = [("", brief.away.abbrev, brief.home.abbrev), *brief.leaders]
        _table(d, left, size * 1.7, right - left, rows, TABLE_SIZE)

    ink = _ink_height(base, leaders)
    bottom = top + ink + 2 * (PAD + 8)
    _panel(base, top, bottom, None)
    _centred(base, top, bottom, leaders, horizontal=False)

    top = bottom + GAP
    bottom = top + TEAM_HEIGHT
    _team(base, brief.home, top, bottom)

    if brief.watch or brief.out_of_market:
        # two columns: the game's own broadcasts, then out-of-market streams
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

        size = 28  # one size for both columns, shrunk until they fit side by side
        while size > MIN_SIZE and sum(natural(size)) > avail:
            size -= 1
        widths = natural(size)
        if sum(widths) > avail:  # still too wide at MIN_SIZE: split the room evenly
            widths = [avail / len(columns)] * len(columns)
        # out of market starts just to the right of the game's broadcasts
        xs = [left, left + widths[0] + col_gap][: len(columns)]
        step = size * 1.25
        top = bottom + GAP
        bottom = int(top + 2 * PAD + step * max(len(lines) for lines in columns))
        if bottom + BORDER > base.height:  # grow the canvas with the background's colour
            grown = Image.new("RGBA", (w, bottom + BORDER), base.getpixel((0, base.height - 1)))
            grown.alpha_composite(base)
            base = grown
        _panel(base, top, bottom, None)
        draw = ImageDraw.Draw(base)
        for c, lines in enumerate(columns):
            x, y = xs[c], top + PAD
            for i, text in enumerate(lines):
                path = BOLD if i == 0 else FONT
                cell = clip(text, path, size, widths[c])
                draw.text((x, y), cell, font=font(path, size), fill=INK)
                y += step

    base = base.crop((MARGIN - BORDER, TOP - BORDER, w - MARGIN + BORDER, bottom + BORDER))
    out = io.BytesIO()
    base.convert("RGB").save(out, format="PNG")
    return out.getvalue()
