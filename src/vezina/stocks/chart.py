"""A team's stock chart (pure: price history in, PNG bytes out).

Black background like the standings images: logo, team and current price on
top, the change since the previous price, and the price history as a line in
the team's colour (lightened when too dark to see on black).
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

from vezina.games.brief import BOLD, FONT, INK, MUTED, font, text_width

WIDTH, HEIGHT = 900, 380
PAD = 32
LOGO = 72
UP = (88, 214, 141, 255)
DOWN = (240, 98, 98, 255)
GRID = (255, 255, 255, 40)
MIN_LINE_LUMA = 110  # team colours darker than this are mixed towards white


def line_colour(color: tuple[int, int, int]) -> tuple[int, int, int, int]:
    r, g, b = color
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    if luma >= MIN_LINE_LUMA:
        return r, g, b, 255
    k = (MIN_LINE_LUMA - luma) / (255 - luma)  # how far to move towards white
    return (round(r + (255 - r) * k), round(g + (255 - g) * k), round(b + (255 - b) * k), 255)


SAMPLES = 24  # curve points drawn between two prices
SUPERSAMPLE = 3  # the line is drawn this many times larger, then scaled down (anti-aliasing)


def smooth(knots: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """A smooth curve through `knots` (x increasing): monotone cubic
    (Fritsch-Carlson) interpolation, so it never overshoots between two prices
    (no fake highs or lows) and stays flat where the price was flat."""
    pts = [k for i, k in enumerate(knots) if i == 0 or k[0] > knots[i - 1][0]]
    n = len(pts)
    if n < 3:
        return list(pts)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    d = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(n - 1)]
    m = [d[0], *((d[i - 1] + d[i]) / 2 for i in range(1, n - 1)), d[-1]]
    for i in range(n - 1):
        if d[i] == 0:
            m[i] = m[i + 1] = 0.0
            continue
        a, b = m[i] / d[i], m[i + 1] / d[i]
        if a < 0 or b < 0 or (i and d[i - 1] * d[i] <= 0):
            m[i] = 0.0  # turning point: flat tangent
        elif (r := a * a + b * b) > 9:
            t = 3 / r**0.5
            m[i], m[i + 1] = t * a * d[i], t * b * d[i]
    out = []
    for i in range(n - 1):
        h = xs[i + 1] - xs[i]
        for k in range(SAMPLES):
            t = k / SAMPLES
            h00, h10 = 2 * t**3 - 3 * t**2 + 1, t**3 - 2 * t**2 + t
            h01, h11 = -2 * t**3 + 3 * t**2, t**3 - t**2
            y = h00 * ys[i] + h10 * h * m[i] + h01 * ys[i + 1] + h11 * h * m[i + 1]
            out.append((xs[i] + t * h, y))
    out.append(pts[-1])
    return out


def _draw_smooth_line(
    image: Image.Image, points: Sequence[tuple[float, float]], colour: tuple[int, int, int, int]
) -> None:
    """Anti-aliased 4 px line: drawn SUPERSAMPLE times larger and scaled down."""
    if len(points) < 2:
        return
    k, pad = SUPERSAMPLE, 6
    x0 = int(min(x for x, _ in points)) - pad
    y0 = int(min(y for _, y in points)) - pad
    x1 = int(max(x for x, _ in points)) + pad
    y1 = int(max(y for _, y in points)) + pad
    big = Image.new("RGBA", ((x1 - x0) * k, (y1 - y0) * k), (0, 0, 0, 0))
    ImageDraw.Draw(big).line(
        [((x - x0) * k, (y - y0) * k) for x, y in points], fill=colour, width=4 * k, joint="curve"
    )
    image.alpha_composite(big.resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS), (x0, y0))


def change(history: Sequence[tuple[datetime, int]]) -> int:
    """Price change since the previous recorded price (0 with fewer than two)."""
    return history[-1][1] - history[-2][1] if len(history) > 1 else 0


def render(
    abbrev: str,
    name: str,
    color: tuple[int, int, int],
    history: Sequence[tuple[datetime, int]],
    logo: Path | None = None,
    until: datetime | None = None,
    delta: int | None = None,
) -> bytes:
    """The chart; `delta` (default: the change since the previous price) is
    shown under the latest value."""
    image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 255))
    draw = ImageDraw.Draw(image)
    x = PAD
    if logo is not None and logo.is_file():
        mark = Image.open(logo).convert("RGBA").resize((LOGO, LOGO))
        image.alpha_composite(mark, (PAD, PAD - 6))
        x += LOGO + 18
    draw.text((x, PAD - 4), abbrev, font=font(BOLD, 40), fill=INK)
    draw.text((x, PAD + 42), name, font=font(FONT, 24), fill=MUTED)

    price = history[-1][1] if history else 0
    delta = change(history) if delta is None else delta
    price_text = f"{price} pts"
    right = WIDTH - PAD
    draw.text(
        (right - text_width(price_text, BOLD, 44), PAD - 8),
        price_text,
        font=font(BOLD, 44),
        fill=INK,
    )
    delta_text = f"▲ +{delta}" if delta > 0 else f"▼ {delta}" if delta < 0 else "— 0"
    draw.text(
        (right - text_width(delta_text, FONT, 26), PAD + 44),
        delta_text,
        font=font(FONT, 26),
        fill=UP if delta > 0 else DOWN if delta < 0 else MUTED,
    )

    top, bottom = PAD + 110, HEIGHT - PAD - 30
    left, plot_right = PAD + 44, WIDTH - PAD
    values = [p for _, p in history] or [0]
    low, high = min(values), max(values)
    if high == low:
        low, high = low - 1, high + 1

    def y_at(value: float) -> float:
        return bottom - (value - low) / (high - low) * (bottom - top)

    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    grid = ImageDraw.Draw(layer)
    for value in (low, high):
        y = y_at(value)
        grid.line((left, y, plot_right, y), fill=GRID, width=1)
        label = str(value)
        draw.text(
            (left - 10 - text_width(label, FONT, 20), y - 12),
            label,
            font=font(FONT, 20),
            fill=MUTED,
        )
    image.alpha_composite(layer)

    # x follows time, from the first recorded price to `until` (default: the
    # last change); the curve passes through every price and holds flat after
    # the last one
    start = history[0][0] if history else None
    end_at = max(until or history[-1][0], history[-1][0]) if history else None

    def x_at(at: datetime) -> float:
        if start is None or end_at is None or end_at <= start:
            return plot_right
        return (
            left
            + (plot_right - left) * (at - start).total_seconds() / (end_at - start).total_seconds()
        )

    knots = [(x_at(at), float(value)) for at, value in history]
    if history and end_at is not None and x_at(end_at) > knots[-1][0] + 1:
        knots.append((x_at(end_at), float(history[-1][1])))
    points = [(x, y_at(v)) for x, v in smooth(knots)]
    colour = line_colour(color)
    _draw_smooth_line(image, points, colour)
    if points:
        lx, ly = points[-1]
        draw.ellipse((lx - 6, ly - 6, lx + 6, ly + 6), fill=colour)
    if start is not None and end_at is not None:
        draw.text((left, bottom + 8), f"{start:%b %d}", font=font(FONT, 20), fill=MUTED)
        end = f"{end_at:%b %d}"
        draw.text(
            (plot_right - text_width(end, FONT, 20), bottom + 8),
            end,
            font=font(FONT, 20),
            fill=MUTED,
        )
    out = io.BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()
