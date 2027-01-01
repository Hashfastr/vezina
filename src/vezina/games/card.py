"""Drawing shared by the game images (pure: PIL in, PNG bytes out).

The pre-game brief (games.brief), /score (games.score_image), the end-of-period
card (games.period_card) and the end-of-game card (games.final_card) share one
look: light text on a vertical gradient from the home team's colour (top) to the
away team's (bottom), softened by a light gray wash, with sections separated by
thin inset lines.

Nothing wraps: every line and table is drawn at the largest font size (up to
its nominal size) whose width fits its box, and a line that still doesn't fit
at the minimum size is cut with an ellipsis. An image is as tall as its content
(`compose` draws the sections on a tall transparent layer, then crops it).
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DATA = Path(__file__).parent / "data"
FONT = DATA / "fonts" / "DejaVuSansCondensed.ttf"
BOLD = DATA / "fonts" / "DejaVuSansCondensed-Bold.ttf"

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
TABLE_SIZE = 32
LOGO = 112
HEADING_SIZE = 36

Fill = tuple[int, int, int, int]
# one section: draws at y on the text layer, returns the y below it
Section = Callable[[ImageDraw.ImageDraw, Image.Image, float], float]


@cache
def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


def text_width(text: str, path: Path, size: int) -> float:
    return font(path, size).getlength(text)


def widest(texts: Sequence[str], path: Path, size: int) -> float:
    return max((text_width(t, path, size) for t in texts), default=0)


def largest_size(start: int, fits: Callable[[int], bool]) -> int:
    """Largest size <= `start` at which `fits(size)`; MIN_SIZE if none does."""
    size = start
    while size > MIN_SIZE and not fits(size):
        size -= 1
    return size


def fit_size(texts: Sequence[str], path: Path, size: int, width: float) -> int:
    """Largest size <= `size` (>= MIN_SIZE) at which every text fits `width`."""
    return largest_size(size, lambda s: widest(texts, path, s) <= width)


def clip(text: str, path: Path, size: int, width: float) -> str:
    """`text`, cut with an ellipsis if it is wider than `width` at `size`."""
    if text_width(text, path, size) <= width:
        return text
    while text and text_width(text + "…", path, size) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def line(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    width: float,
    size: int,
    path: Path = FONT,
    fill: Fill = INK,
) -> int:
    """Draw one fitted line; returns the size used (for line spacing)."""
    size = fit_size([text], path, size, width)
    draw.text(xy, clip(text, path, size, width), font=font(path, size), fill=fill)
    return size


def centred(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    width: float,
    size: int,
    path: Path = FONT,
    fill: Fill = INK,
) -> int:
    """One line centred on `x`, fitted to `width`; returns the size used."""
    size = fit_size([text], path, size, width)
    draw.text((x, y), clip(text, path, size, width), font=font(path, size), fill=fill, anchor="ma")
    return size


def heading(draw: ImageDraw.ImageDraw, y: float, text: str, x: float = PAD_X) -> float:
    """A bold section heading; returns the y below it."""
    draw.text((x, y), text, font=font(BOLD, HEADING_SIZE), fill=INK)
    return y + HEADING_SIZE * 1.6


@dataclass(frozen=True)
class TeamLogo:
    """A team's logo in a line of text (its abbreviation where there is no
    logo file: an all-star side)."""

    abbrev: str
    path: Path | None = None


Part = str | TeamLogo  # a piece of a line: text, or a team's logo
LOGO_SCALE = 1.4  # an inline logo's square, against the line's font size


@cache
def _logo(path: Path, size: int) -> Image.Image | None:
    """The logo at `path` trimmed to fill a `size` square (fit_trimmed);
    None if it can't be read. Kept: the same few logos are drawn again and again."""
    try:
        with Image.open(path) as source:
            return fit_trimmed(source, size)
    except OSError:
        return None


def logo_image(part: TeamLogo, box: int) -> Image.Image | None:
    if part.path is None or not part.path.is_file():
        return None
    return _logo(part.path, box)


def part_width(part: Part, path: Path, size: int) -> float:
    if isinstance(part, str):
        return text_width(part, path, size)
    box = round(size * LOGO_SCALE)
    return box if logo_image(part, box) is not None else text_width(part.abbrev, BOLD, size)


def rich_width(parts: Sequence[Part], path: Path, size: int) -> float:
    return sum(part_width(p, path, size) for p in parts)


def draw_rich(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    xy: tuple[float, float],
    parts: Sequence[Part],
    size: int,
    path: Path = FONT,
    fill: Fill = INK,
    outline: Fill | None = None,
) -> float:
    """Draw `parts` left to right from `xy` (the text's top), each logo
    centred on the text's height; returns the x after the last part. With
    `outline`, the text gets an edge of that colour."""
    x, y = xy
    edge = 3 if outline is not None else 0
    box = round(size * LOGO_SCALE)
    for part in parts:
        if isinstance(part, TeamLogo):
            image = logo_image(part, box)
            if image is not None:
                layer.alpha_composite(image, (int(x), int(y + size * 0.58 - box / 2)))
                x += box
                continue
            text, face = part.abbrev, font(BOLD, size)
        else:
            text, face = part, font(path, size)
        draw.text((x, y), text, font=face, fill=fill, stroke_width=edge, stroke_fill=outline)
        x += face.getlength(text)
    return x


def centred_rich(
    draw: ImageDraw.ImageDraw,
    layer: Image.Image,
    x: float,
    y: float,
    parts: Sequence[Part],
    width: float,
    size: int,
    path: Path = FONT,
    fill: Fill = INK,
) -> int:
    """`parts` centred on `x`, shrunk to fit `width`; returns the size used."""
    size = largest_size(size, lambda s: rich_width(parts, path, s) <= width)
    draw_rich(draw, layer, (x - rich_width(parts, path, size) / 2, y), parts, size, path, fill)
    return size


def with_logo(layer: Image.Image, path: Path | None, xy: tuple[float, float], size: int) -> bool:
    """A team logo in the `size` square at `xy` (trimmed to fill it); False
    (nothing drawn) if there is no logo file."""
    image = logo_image(TeamLogo("", path), size)
    if image is None:
        return False
    layer.alpha_composite(image, (int(xy[0]), int(xy[1])))
    return True


def table(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    width: float,
    rows: Sequence[Sequence[str]],
    size: int,
    header: bool = True,
    gap: int = 16,
    *,
    layer: Image.Image | None = None,
    header_logos: Sequence[Path | None] | None = None,
    row_logos: Sequence[Path | None] | None = None,
) -> float:
    """Left-aligned columns sized to their widest cell; the header row is bold.
    Shrinks the font until the whole table fits `width`. Returns the bottom y.

    With a `layer`: `header_logos` (one per column, None for text) shows a
    team's logo in place of a header cell, and `row_logos` (one per row under
    the header) puts a team's logo at the start of each row."""
    if not rows:
        return y
    cols = len(rows[0])
    heads = list(header_logos or [None] * cols) if layer is not None else [None] * cols
    leading = list(row_logos or []) if layer is not None else []

    def box(s: int) -> int:
        return round(s * LOGO_SCALE)

    def widths(s: int) -> list[float]:
        out = []
        for c in range(cols):
            cells = [
                text_width(r[c], BOLD if header and i == 0 else FONT, s)
                for i, r in enumerate(rows)
                if not (header and i == 0 and heads[c] is not None)
            ]
            if header and heads[c] is not None:
                cells.append(box(s))
            out.append(max(cells, default=0))
        return out

    def lead(s: int) -> float:
        return box(s) + gap if leading else 0

    size = largest_size(size, lambda s: lead(s) + sum(widths(s)) + gap * (cols - 1) <= width)
    col_w = widths(size)
    start = x + lead(size)
    spare = max(0.0, width - lead(size) - sum(col_w) - gap * (cols - 1))
    extra = min(spare / max(cols - 1, 1), size * 1.5)  # some air, not a spread-out table
    step = size * 1.45
    logo_y = size * 0.58 - box(size) / 2  # a logo centred on its row's text
    for i, row in enumerate(rows):
        is_head = header and i == 0
        path = BOLD if is_head else FONT
        data = i - (1 if header else 0)
        if leading and not is_head and 0 <= data < len(leading) and layer is not None:
            with_logo(layer, leading[data], (x, y + logo_y), box(size))
        cx = start
        for c, cell in enumerate(row):
            logo = heads[c] if is_head else None
            if (
                logo is not None
                and layer is not None
                and with_logo(layer, logo, (cx, y + logo_y), box(size))
            ):
                cx += col_w[c] + gap + extra
                continue
            avail = col_w[c] if c < cols - 1 else width - (cx - x)
            draw.text(
                (cx, y),
                clip(cell, path, size, avail),
                font=font(path, size),
                fill=MUTED if is_head else INK,
            )
            cx += col_w[c] + gap + extra
        y += step
    return y


# one group of a two-team table: its title, then (text, value) rows per team
Group = tuple[str, Sequence[tuple[str, str]], Sequence[tuple[str, str]]]
TEAM_SIZE = 34  # the team abbreviations over the columns
GROUP_SIZE = 26  # a group's title
ROW_SIZE = 28
COL_GAP = 56  # between the two team columns
VALUE_GAP = 18  # between a row's text and its value


def team_columns(
    draw: ImageDraw.ImageDraw,
    y: float,
    teams: tuple[str, str],
    groups: Sequence[Group],
    empty: str = "-",
    *,
    layer: Image.Image | None = None,
    logos: tuple[Path | None, Path | None] = (None, None),
) -> float:
    """Two columns, the away team left and the home team right, under their
    logos (with a `layer`; their abbreviations without one, or a logo file):
    each group's title (muted) across both, then its rows, the text at the
    left of a column and its value right-aligned. One font size for every
    row, shrunk until the widest fits its column. Returns the bottom y."""
    col_w = (WIDTH - 2 * PAD_X - COL_GAP) / 2
    xs = (PAD_X, PAD_X + col_w + COL_GAP)
    box = round(TEAM_SIZE * 1.6)
    drew_logo = False
    for abbrev, logo, x in zip(teams, logos, xs, strict=True):
        if layer is not None and with_logo(layer, logo, (x, y), box):
            drew_logo = True
        else:
            draw.text((x, y), abbrev, font=font(BOLD, TEAM_SIZE), fill=INK)
    y += box + 14 if drew_logo else TEAM_SIZE * 1.5
    rows = [r for _, away, home in groups for r in (*away, *home)]

    def fits(s: int) -> bool:
        return all(
            text_width(t, FONT, s) + VALUE_GAP + text_width(v, BOLD, s) <= col_w for t, v in rows
        )

    size = largest_size(ROW_SIZE, fits)
    for title, *sides in groups:
        draw.text((PAD_X, y), title, font=font(BOLD, GROUP_SIZE), fill=MUTED)
        y += GROUP_SIZE * 1.45
        depth = max(1, *(len(s) for s in sides))
        for side, x in zip(sides, xs, strict=True):
            cy = y
            for text, value in side or ((empty, ""),):
                room = col_w - (text_width(value, BOLD, size) + VALUE_GAP if value else 0)
                shown = clip(text, FONT, size, room)
                draw.text((x, cy), shown, font=font(FONT, size), fill=INK if value else MUTED)
                if value:
                    right = (x + col_w, cy)
                    draw.text(right, value, font=font(BOLD, size), fill=INK, anchor="ra")
                cy += size * 1.35
        y += depth * size * 1.35 + size * 0.5
    return y


def open_rgba(path: Path | None, size: int) -> Image.Image | None:
    """The image at `path` as RGBA, `size` square; None if it is missing or unreadable."""
    if path is None or not path.is_file():
        return None
    try:
        with Image.open(path) as source:
            return source.convert("RGBA").resize((size, size))
    except OSError:
        return None


def fit_trimmed(image: Image.Image, size: int) -> Image.Image:
    """`image` without its transparent margin, scaled (keeping its shape) to
    fit a `size` square and centred in it: a logo drawn as large as it can be."""
    source = image.convert("RGBA")
    box = source.getchannel("A").getbbox()
    if box is not None:
        source = source.crop(box)
    scale = size / max(source.size)
    w, h = max(1, round(source.width * scale)), max(1, round(source.height * scale))
    square = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    square.alpha_composite(
        source.resize((w, h), Image.Resampling.LANCZOS), ((size - w) // 2, (size - h) // 2)
    )
    return square


def paste_logo(
    layer: Image.Image, path: Path | None, x: int, y: int, size: int = LOGO, trim: bool = False
) -> bool:
    """Composite a logo in the `size` square at (x, y); with `trim`, its
    transparent margin is cut first so it fills the square (fit_trimmed).
    False (nothing drawn) if it can't be read."""
    if trim:
        if path is None or not path.is_file():
            return False
        try:
            with Image.open(path) as source:
                logo = fit_trimmed(source, size)
        except OSError:
            return False
    else:
        logo = open_rgba(path, size)
        if logo is None:
            return False
    layer.alpha_composite(logo, (x, y))
    return True


def circle_crop(image: Image.Image, size: int, backdrop: Fill | None = None) -> Image.Image:
    """`image` scaled to fill a `size` square (centre-cropped, no stretching)
    and masked to a circle: transparent outside it. With `backdrop`, the
    image's own transparency shows that colour instead (a cut-out headshot
    then sits on a visible disc)."""
    source = image.convert("RGBA")
    if backdrop is not None:
        disc = Image.new("RGBA", source.size, backdrop)
        disc.alpha_composite(source)
        source = disc
    scale = size / min(source.size)
    w, h = max(size, round(source.width * scale)), max(size, round(source.height * scale))
    source = source.resize((w, h), Image.Resampling.LANCZOS)
    left, top = (w - size) // 2, (h - size) // 2
    square = source.crop((left, top, left + size, top + size))
    # drawn 4x and shrunk, so the circle's edge is smooth
    big = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(big).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = big.resize((size, size), Image.Resampling.LANCZOS)
    alpha = Image.new("L", (size, size), 0)
    alpha.paste(square.getchannel("A"), mask=mask)
    square.putalpha(alpha)
    return square


def ruled_caption(
    draw: ImageDraw.ImageDraw,
    y: float,
    text: str | Sequence[Part],
    size: int,
    fill: Fill,
    path: Path = BOLD,
    gap: int = 24,
    inset: int = PAD_X,
    thickness: int = 3,
    outline: Fill | None = None,
    image_width: int = WIDTH,
    layer: Image.Image | None = None,
) -> float:
    """`text` (plain, or parts with team logos: then on `layer`) centred on
    the (`image_width` wide) image with a straight line on either side of it,
    from `inset` to `gap` short of the text; returns the y below it. With
    `outline`, text and lines get an edge of that colour (a colour that must
    read on any team's gradient)."""
    width = image_width - 2 * inset
    room = width - 2 * (gap + 40)  # keeps some line showing
    edge = 3 if outline is not None else 0
    if isinstance(text, str) or layer is None:
        plain = (
            text
            if isinstance(text, str)
            else "".join(p if isinstance(p, str) else p.abbrev for p in text)
        )
        size = fit_size([plain], path, size, room)
        shown = clip(plain, path, size, room)
        half = text_width(shown, path, size) / 2
        draw.text(
            (image_width / 2, y),
            shown,
            font=font(path, size),
            fill=fill,
            anchor="ma",
            stroke_width=edge,
            stroke_fill=outline,
        )
        top, bottom = font(path, size).getbbox(shown, anchor="ma")[1::2]
    else:
        size = largest_size(size, lambda s: rich_width(text, path, s) <= room)
        half = rich_width(text, path, size) / 2
        draw_rich(draw, layer, (image_width / 2 - half, y), text, size, path, fill, outline)
        top, bottom = font(path, size).getbbox("A", anchor="la")[1::2]
    mid = y + (top + bottom) / 2
    for x0, x1 in (
        (inset, image_width / 2 - half - gap),
        (image_width / 2 + half + gap, image_width - inset),
    ):
        if outline is not None:
            box = (x0 - edge, mid - thickness / 2 - edge, x1 + edge, mid + thickness / 2 + edge)
            draw.rectangle(box, fill=outline)
        draw.line((x0, mid, x1, mid), fill=fill, width=thickness)
    return y + size * 1.3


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


@dataclass(frozen=True)
class Invite:
    """The server's name over its invite link ([bot] server_name / invite_link),
    drawn at the bottom of the game images; either may be "" (left out)."""

    server_name: str = ""
    link: str = ""

    def __bool__(self) -> bool:
        return bool(self.server_name or self.link)


NO_INVITE = Invite()
INVITE_ROOM = 300  # canvas height an invite may take, with its separator
SERVER_SIZE = 34  # the server's name, over its invite
INVITE_SIZE = 44  # the invite link: large enough to read and type


def invite_block(draw: ImageDraw.ImageDraw, invite: Invite, y: float, width: int = WIDTH) -> float:
    """The server's name (bold, muted) over its invite link (large, bold,
    white), centred in `width`; returns the y below them."""
    room = width - 2 * PAD_X
    if invite.server_name:
        y += centred(draw, width / 2, y, invite.server_name, room, SERVER_SIZE, BOLD, MUTED) * 1.3
    if invite.link:
        y += centred(draw, width / 2, y, invite.link, room, INVITE_SIZE, BOLD) * 1.25
    return y


def stack(
    sections: Sequence[Section], width: int = WIDTH, canvas: int = 4000, y: float = PAD_Y
) -> tuple[Image.Image, float, list[float]]:
    """Draw `sections` down a transparent `width` x `canvas` layer from `y`,
    a separator's room between each. Returns the layer, the y below the last
    section, and the separators' y (to draw on the image, see `rules`)."""
    layer = Image.new("RGBA", (width, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    separators: list[float] = []
    for i, section in enumerate(sections):
        if i:
            separators.append(y + SEP_SPACE)
            y += 2 * SEP_SPACE
        y = section(draw, layer, y)
    return layer, y, separators


def paint(
    size: tuple[int, int],
    top: tuple[int, int, int],
    bottom: tuple[int, int, int],
) -> Image.Image:
    """The background: the `top` -> `bottom` gradient."""
    return background(top, bottom, size[1], size[0])


def rules(image: Image.Image, lines: Iterable[tuple[float, float, float, float]]) -> None:
    """Draw separator lines (x0, y0, x1, y1) on `image`, composited so they
    stay translucent over the gradient."""
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for line_xy in lines:
        draw.line(line_xy, fill=SEPARATOR, width=2)
    image.alpha_composite(overlay)


def png_bytes(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def compose(
    sections: Sequence[Section],
    top: tuple[int, int, int],
    bottom: tuple[int, int, int],
    canvas: int = 4000,
    centre: bool = False,
    footer: Section | None = None,
    invite: Invite = NO_INVITE,
) -> bytes:
    """Draw `sections` top to bottom, a separator between each, on the
    `top` -> `bottom` gradient, cropped to the content; PNG bytes.

    `canvas` is a height the content can't exceed. `centre` shifts the
    sections, as a block, to the middle (they stay left-aligned to each
    other). Then, centred on the image itself (not shifted with the block):
    the `invite` under a separator, and `footer`, without one."""
    layer, y, separators = stack(sections, WIDTH, canvas)
    tail = Image.new("RGBA", (WIDTH, canvas), (0, 0, 0, 0))  # not shifted
    tail_draw = ImageDraw.Draw(tail)
    if invite:
        separators.append(y + SEP_SPACE)
        y = invite_block(tail_draw, invite, y + 2 * SEP_SPACE)
    if footer is not None:
        y = footer(tail_draw, tail, y + 2 * SEP_SPACE)
    height = min(int(y) + PAD_Y, canvas)
    image = paint((WIDTH, height), top, bottom)
    text = layer.crop((0, 0, WIDTH, height))
    box = text.getbbox() if centre else None
    shift = 0 if box is None else (WIDTH - (box[2] - box[0])) // 2 - box[0]
    if shift >= 0:
        image.alpha_composite(text, (shift, 0))
    else:
        image.alpha_composite(text.crop((-shift, 0, WIDTH, height)))
    image.alpha_composite(tail.crop((0, 0, WIDTH, height)))
    rules(image, ((SEP_INSET, sy, WIDTH - SEP_INSET, sy) for sy in separators))
    return png_bytes(image)
