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
) -> bytes:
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
    delta = change(history)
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
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    grid = ImageDraw.Draw(layer)
    for value in (low, high):
        y = bottom - (value - low) / (high - low) * (bottom - top)
        grid.line((left, y, plot_right, y), fill=GRID, width=1)
        label = str(value)
        draw.text(
            (left - 10 - text_width(label, FONT, 20), y - 12),
            label,
            font=font(FONT, 20),
            fill=MUTED,
        )
    image.alpha_composite(layer)

    # x follows time (a price holds until the next change, so the line steps)
    # from the first recorded price to `until` (default: the last change)
    start = history[0][0] if history else None
    end_at = max(until or history[-1][0], history[-1][0]) if history else None

    def x_at(at: datetime) -> float:
        if start is None or end_at is None or end_at <= start:
            return plot_right
        return (
            left
            + (plot_right - left) * (at - start).total_seconds() / (end_at - start).total_seconds()
        )

    def y_at(value: int) -> float:
        return bottom - (value - low) / (high - low) * (bottom - top)

    points: list[tuple[float, float]] = []
    for i, (at, value) in enumerate(history):
        if i:
            points.append((x_at(at), points[-1][1]))  # hold the previous price
        points.append((x_at(at), y_at(value)))
    if history and end_at is not None:
        points.append((x_at(end_at), y_at(history[-1][1])))
    colour = line_colour(color)
    if len(points) > 1:
        draw.line(points, fill=colour, width=4, joint="curve")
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
