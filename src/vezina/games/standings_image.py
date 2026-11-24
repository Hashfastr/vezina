"""League standings as one image (pure: rows in, PNG bytes out).

Same look as the pre-game brief (games.brief): light text on a gradient under
a light gray wash, thin inset separators between sections. The colours are
neutral slate instead of team colours. One section per division, in DIVISIONS
order, each a table:

    #  [logo] TEAM   GP   W   L  OT  PTS   P%   L10   STRK

Nothing wraps: the tables share one font size, the largest at which the widest
division fits the image.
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
    SEP_INSET,
    SEP_SPACE,
    SEPARATOR,
    WIDTH,
    background,
    clip,
    font,
    text_width,
)
from vezina.games.standings import format_pct, group_by_division
from vezina.nhl.models import StandingRow

FILENAME = "standings.png"
# neutral slate, top to bottom (background() darkens them a little more)
TOP_COLOUR = (100, 108, 122)
BOTTOM_COLOUR = (62, 66, 76)
TITLE_SIZE = 36
TABLE_SIZE = 30
GAP = 22  # between columns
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


def _widths(rows: Sequence[Sequence[str]], size: int, logo: int) -> list[float]:
    widths = [
        max(text_width(r[c], BOLD if i == 0 else FONT, size) for i, r in enumerate(rows))
        for c in range(len(HEADERS))
    ]
    widths[1] += logo + LOGO_GAP  # the team column carries the logo
    return widths


def table_size(divisions: Sequence[Sequence[Sequence[str]]], width: float) -> int:
    """Largest size <= TABLE_SIZE at which every division table fits `width`."""
    size = TABLE_SIZE
    while size > MIN_SIZE:
        logo = round(size * 1.15)
        if all(sum(_widths(d, size, logo)) + GAP * (len(HEADERS) - 1) <= width for d in divisions):
            break
        size -= 1
    return size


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
    logo = round(size * 1.15)
    widths = _widths(table, size, logo)
    step = size * 1.5
    for i, row in enumerate(table):
        path = BOLD if i == 0 else FONT
        x = left
        for c, text in enumerate(row):
            w = widths[c]
            cx = x
            if c == 1 and i > 0:
                image = logos / f"{text}.png" if logos is not None else None
                if image is not None and image.is_file():
                    mark = Image.open(image).convert("RGBA").resize((logo, logo))
                    layer.alpha_composite(mark, (int(x), int(y + (size - logo) / 2 + size * 0.1)))
                cx = x + logo + LOGO_GAP
            elif c == 1:
                cx = x + logo + LOGO_GAP  # header lines up with the abbreviations
            if c in RIGHT:
                cx = x + w - text_width(text, path, size)
            draw.text((cx, y), text, font=font(path, size), fill=MUTED if i == 0 else INK)
            x += w + GAP
        y += step
    return y


def render(rows: Sequence[StandingRow], logos: Path | None = None) -> bytes:
    """The standings image as PNG bytes; `logos` holds {ABBR}.png team logos."""
    divisions = group_by_division(rows)
    size = table_size(
        [[HEADERS, *(cells(r) for r in rs)] for rs in divisions.values()], WIDTH - 2 * PAD_X
    )
    layer = Image.new("RGBA", (WIDTH, 6000), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    separators: list[float] = []
    y: float = PAD_Y
    for i, (division, rs) in enumerate(divisions.items()):
        if i:
            separators.append(y + SEP_SPACE)
            y += 2 * SEP_SPACE
        conference = rs[0].conference
        title = f"{division} Division" + (f" · {conference}" if conference else "")
        y = _division(layer, draw, title, rs, size, logos, y)
    if not divisions:
        draw.text((PAD_X, y), "No standings yet", font=font(FONT, TABLE_SIZE), fill=MUTED)
        y += TABLE_SIZE * 1.5
    height = int(y) + PAD_Y
    image = background(TOP_COLOUR, BOTTOM_COLOUR, height)
    text = layer.crop((0, 0, WIDTH, height))
    box = text.getbbox()  # centre the block, like the pre-game brief
    shift = 0 if box is None else (WIDTH - (box[2] - box[0])) // 2 - box[0]
    image.alpha_composite(text, (max(shift, 0), 0))
    rules = Image.new("RGBA", image.size, (0, 0, 0, 0))
    for sy in separators:
        ImageDraw.Draw(rules).line((SEP_INSET, sy, WIDTH - SEP_INSET, sy), fill=SEPARATOR, width=2)
    image.alpha_composite(rules)
    out = io.BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()
