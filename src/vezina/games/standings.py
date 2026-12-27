"""League standings embeds: group NHL standings by division and render them.

#standings shows images (games.standings_image); these text embeds are only the
fallback when drawing them fails (cogs.standings). Pure: no Discord I/O. One
line per team (a code-block table cannot show custom emojis):
`1. <emoji> **TOR**  GP 20 · 12-6-2 · 26 PTS · .650 · L10 6-3-1 · W2`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime

import discord

from vezina.nhl.models import StandingRow
from vezina.nhl.teams import DIVISIONS
from vezina.services.text import EMBED_DESCRIPTION_MAX

CONFERENCE_COLOURS = {"Eastern": 0x0B3D91, "Western": 0xA6192E}
DEFAULT_COLOUR = 0x5865F2


def group_by_division(rows: Iterable[StandingRow]) -> dict[str, list[StandingRow]]:
    """Rows grouped by division in DIVISIONS order, each sorted by division rank.

    Divisions the API reports that are not in DIVISIONS are appended after them.
    """
    groups: dict[str, list[StandingRow]] = {d: [] for d in DIVISIONS}
    for row in rows:
        groups.setdefault(row.division, []).append(row)
    return {d: sorted(rs, key=lambda r: r.division_rank) for d, rs in groups.items() if rs}


def format_pct(pct: float | None) -> str:
    """Hockey-style percentage (points, saves): 0.65 -> '.650', 1.0 -> '1.000',
    None (unknown) -> '-'."""
    if pct is None:
        return "-"
    return f"{pct:.3f}".removeprefix("0")


def format_row(row: StandingRow, emoji: str) -> str:
    streak = row.streak or "-"
    return (
        f"{row.division_rank}. {emoji} **{row.abbrev}**  GP {row.games_played} · "
        f"{row.record} · {row.points} PTS · {format_pct(row.point_pct)} · "
        f"L10 {row.l10} · {streak}"
    )


def render_division(
    division: str,
    rows: list[StandingRow],
    emoji_for: Callable[[str], str],
    updated: datetime | None = None,
) -> discord.Embed:
    """One embed for a division; `emoji_for(abbrev)` gives the inline team emoji."""
    conference = rows[0].conference if rows else ""
    description = "\n".join(format_row(r, emoji_for(r.abbrev)) for r in rows)
    embed = discord.Embed(
        title=f"{division} Division",
        description=description[:EMBED_DESCRIPTION_MAX],
        colour=CONFERENCE_COLOURS.get(conference, DEFAULT_COLOUR),
        timestamp=updated,
    )
    embed.set_footer(text=f"{conference} Conference · Updated" if conference else "Updated")
    return embed


def render_standings(
    rows: Iterable[StandingRow],
    emoji_for: Callable[[str], str],
    updated: datetime | None = None,
) -> list[discord.Embed]:
    """All division embeds in DIVISIONS order (one message carries up to 10)."""
    return [render_division(d, rs, emoji_for, updated) for d, rs in group_by_division(rows).items()]
