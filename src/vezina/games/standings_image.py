"""League standings as one image per division (pure: rows in, PNGs out).

Same type and table style as the pre-game brief (games.brief): light text, on a
plain black background. Each division is a titled table:

    #  [logo] TEAM   GP   W   L  OT  PTS   P%   L10   STRK

Nothing wraps: all divisions share one font size, the largest at which the
widest division fits the image width.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageDraw

from vezina.games.brief import (
    BOLD,
    FONT,
    INK,
    MIN_SIZE,
    MUTED,
    PAD_X,
    PAD_Y,
    WIDTH,
    clip,
    font,
    largest_size,
    text_width,
)
from vezina.games.standings import format_pct, group_by_division
from vezina.nhl.models import StandingRow

BACKGROUND = (0, 0, 0, 255)  # plain black
TITLE_SIZE = 36
TABLE_SIZE = 30
GAP = 22  # between columns
MARGIN = 32  # background left around the table after trimming
LOGO_GAP = 10  # between a logo and the team abbreviation

HEADERS = ("#", "Team", "GP", "W", "L", "OT", "PTS", "P%", "L10", "STRK")
RIGHT = frozenset({0, 2, 3, 4, 5, 6, 7})  # numeric columns are right-aligned


def cells(row: StandingRow) -> tuple[str, ...]:
    return (
        str(row.division_rank),
        row.abbrev,
        str(row.games_played),
        str(row.wins),
        str(row.losses),
        str(row.ot_losses),
        str(row.points),
        format_pct(row.point_pct),
        row.l10,
        row.streak or "-",
    )


def _logo_size(size: int) -> int:
    return round(size * 1.15)


def _widths(rows: Sequence[Sequence[str]], size: int, logo: int) -> list[float]:
    widths = [
        max(text_width(r[c], BOLD if i == 0 else FONT, size) for i, r in enumerate(rows))
        for c in range(len(HEADERS))
    ]
    widths[1] += logo + LOGO_GAP  # the team column carries the logo
    return widths


def table_size(divisions: Sequence[Sequence[Sequence[str]]], width: float) -> int:
    """Largest size <= TABLE_SIZE at which every division table fits `width`."""

    def fits(size: int) -> bool:
        gaps = GAP * (len(HEADERS) - 1)
        return all(sum(_widths(d, size, _logo_size(size))) + gaps <= width for d in divisions)

    return largest_size(TABLE_SIZE, fits)


def _division(
    layer: Image.Image,
    draw: ImageDraw.ImageDraw,
    title: str,
    rows: Sequence[StandingRow],
    size: int,
    logos: Path | None,
    y: float,
) -> float:
    left, width = PAD_X, WIDTH - 2 * PAD_X
    title_size = max(MIN_SIZE, min(TITLE_SIZE, size + 6))
    draw.text(
        (left, y), clip(title, BOLD, title_size, width), font=font(BOLD, title_size), fill=INK
    )
    y += title_size * 1.6
    table = [HEADERS, *(cells(r) for r in rows)]
    logo = _logo_size(size)
    widths = _widths(table, size, logo)
    step = size * 1.5
    for i, row in enumerate(table):
        path = BOLD if i == 0 else FONT
        x = left
        for c, text in enumerate(row):
            w = widths[c]
            # the team column's text follows the logo (the header lines up with it too)
            cx = x + logo + LOGO_GAP if c == 1 else x
            if c == 1 and i > 0:
                image = logos / f"{text}.png" if logos is not None else None
                if image is not None and image.is_file():
                    mark = Image.open(image).convert("RGBA").resize((logo, logo))
                    layer.alpha_composite(mark, (int(x), int(y + (size - logo) / 2 + size * 0.1)))
            if c in RIGHT:
                cx = x + w - text_width(text, path, size)
            draw.text((cx, y), text, font=font(path, size), fill=MUTED if i == 0 else INK)
            x += w + GAP
        y += step
    return y


def filename(division: str) -> str:
    """Attachment name for a division's image, e.g. 'standings-atlantic.png'."""
    slug = "".join(ch for ch in division.lower() if ch.isalnum()) or "division"
    return f"standings-{slug}.png"


def render(rows: Sequence[StandingRow], logos: Path | None = None) -> list[tuple[str, bytes]]:
    """One PNG per division, in DIVISIONS order: [(division, png bytes), ...].
    `logos` holds {ABBR}.png team logos. Each image is trimmed to its table plus
    MARGIN; all share one font size and one width so they match side by side."""
    divisions = group_by_division(rows)
    size = table_size(
        [[HEADERS, *(cells(r) for r in rs)] for rs in divisions.values()], WIDTH - 2 * PAD_X
    )
    inks = [(d, _ink(d, rs, size, logos)) for d, rs in divisions.items()]
    width = max((ink.width for _, ink in inks), default=0) + 2 * MARGIN
    return [(d, _image(ink, width)) for d, ink in inks]


def _ink(division: str, rows: Sequence[StandingRow], size: int, logos: Path | None) -> Image.Image:
    """The division's title and table on a transparent layer, cropped to the ink."""
    layer = Image.new("RGBA", (WIDTH, 2000), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    conference = rows[0].conference if rows else ""
    title = f"{division} Division" + (f" · {conference}" if conference else "")
    _division(layer, draw, title, rows, size, logos, PAD_Y)
    box = layer.getbbox()
    return layer.crop(box) if box else Image.new("RGBA", (1, 1), (0, 0, 0, 0))


def _image(ink: Image.Image, width: int) -> bytes:
    height = ink.height + 2 * MARGIN
    image = Image.new("RGBA", (width, height), BACKGROUND)
    image.alpha_composite(ink, ((width - ink.width) // 2, MARGIN))
    out = io.BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()
