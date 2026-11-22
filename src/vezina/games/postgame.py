"""Post-game summary: three stars and goalie lines as one embed. Pure, no I/O."""

from __future__ import annotations

from datetime import datetime, timedelta

import discord

from vezina.nhl.models import GoalieLine, Star

STAR_ICONS = {1: "⭐⭐⭐", 2: "⭐⭐", 3: "⭐"}
DECISIONS = {"W": "W", "L": "L", "O": "OTL"}
MAX_STARS_WAIT = timedelta(minutes=20)
ARCHIVE_MARGIN = timedelta(minutes=5)


def format_pct(pct: float | None) -> str:
    """0.9123 -> '.912', 1.0 -> '1.000'."""
    if pct is None:
        return "-"
    return f"{pct:.3f}".removeprefix("0")


def star_line(s: Star) -> str:
    goalie = s.position == "G"
    stat = f"{format_pct(s.save_pct)} SV%" if goalie else f"{s.goals} G, {s.assists} A"
    return f"{STAR_ICONS.get(s.star, '⭐')} **{s.name}** ({s.team}) - {stat}"


def goalie_line(g: GoalieLine) -> str:
    decision = f" · {DECISIONS[g.decision]}" if g.decision in DECISIONS else ""
    return (
        f"**{g.team}** {g.name} - {g.saves}/{g.shots_against} saves · "
        f"{format_pct(g.save_pct)} SV% · {g.goals_against} GA{decision}"
    )


def postgame_embed(
    away: str, home: str, stars: list[Star], goalies: list[GoalieLine]
) -> discord.Embed:
    embed = discord.Embed(title=f"📋 Game summary: {away} at {home}")
    embed.add_field(
        name="Three stars",
        value="\n".join(star_line(s) for s in stars) or "Not announced yet.",
        inline=False,
    )
    embed.add_field(
        name="Goalies",
        value="\n".join(goalie_line(g) for g in goalies) or "Unavailable.",
        inline=False,
    )
    return embed


def should_post(
    has_stars: bool, final_at: datetime, now: datetime, archive_after: timedelta
) -> bool:
    """Post once the stars are out, or give up waiting shortly before archive.

    The wait is capped at MAX_STARS_WAIT and always ends ARCHIVE_MARGIN before
    the channel is archived, so the summary lands while the channel exists.
    """
    wait = max(timedelta(0), min(MAX_STARS_WAIT, archive_after - ARCHIVE_MARGIN))
    return has_stars or now - final_at >= wait
