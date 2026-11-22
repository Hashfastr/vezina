"""Pure rendering of game-channel messages (no Discord I/O).

The NHL landing `matchup` section is undocumented, so everything read from it
is optional: a missing or malformed section is left out of the embed.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import discord

from vezina.nhl.models import StandingRow
from vezina.nhl.teams import BY_ABBREV

CONTEXT_LABELS = {"last_5_games": "last 5 games", "regular_season": "season"}


def _team_name(abbrev: str) -> str:
    team = BY_ABBREV.get(abbrev)
    return team.name if team else abbrev


def _name(player: Mapping[str, Any]) -> str:
    return player.get("name", {}).get("default", "?")


def team_line(row: StandingRow | None) -> str:
    if row is None:
        return "No standings yet"
    return f"{row.record} · {row.points} pts\nL10 {row.l10} · Streak {row.streak or '-'}"


CELL_MAX = 20  # keeps a three-column row narrow enough for mobile


def _cell(text: str) -> str:
    text = text.replace("`", "'")  # a backtick would close the code block
    return text if len(text) <= CELL_MAX else text[: CELL_MAX - 1] + "…"


def skater_rows(matchup: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """('Points', 'S. Aho (9)', 'A. Lafrenière (6)') per leader category (away, home)."""
    rows = []
    for leader in matchup.get("skaterComparison", {}).get("leaders", []):
        away, home = leader.get("awayLeader"), leader.get("homeLeader")
        if not (away and home and leader.get("category")):
            continue
        rows.append(
            (
                leader["category"].capitalize(),
                f"{_name(away)} ({away.get('value', '-')})",
                f"{_name(home)} ({home.get('value', '-')})",
            )
        )
    return rows


def skater_table(matchup: Mapping[str, Any], away: str, home: str) -> str | None:
    """Leaders as an aligned monospace table (Discord has no markdown tables):

    ```
            EDM               STL
    Points  L. Draisaitl (9)  J. Neighbours (9)
    ```
    """
    rows = skater_rows(matchup)
    if not rows:
        return None
    table = [("", away, home), *((_cell(a), _cell(b), _cell(c)) for a, b, c in rows)]
    widths = [max(len(r[i]) for r in table) for i in range(2)]
    lines = [f"{a.ljust(widths[0])}  {b.ljust(widths[1])}  {c}".rstrip() for a, b, c in table]
    return "```\n" + "\n".join(lines) + "\n```"


def goalie_lines(side: Mapping[str, Any]) -> list[str]:
    """'J. Korpisalo · 3-0-0 · 1.67 GAA · .940 SV%' for each listed goalie."""
    lines = []
    for g in side.get("leaders", []):
        parts = [_name(g), g.get("record")]
        if (gaa := g.get("gaa")) is not None:
            parts.append(f"{gaa:.2f} GAA")
        if (sv := g.get("savePctg")) is not None:
            parts.append(f"{sv:.3f}".lstrip("0") + " SV%")
        lines.append(" · ".join(p for p in parts if p))
    return lines


def _context(section: Mapping[str, Any]) -> str:
    label = section.get("contextLabel")
    return f" ({CONTEXT_LABELS.get(label, label.replace('_', ' '))})" if label else ""


COUNTRY_FLAGS = {"US": "🇺🇸", "CA": "🇨🇦"}
# Official streaming the API doesn't list per game. Regional blackouts apply.
# Keep in sync with current NHL rights deals when they change.
STREAMING_NOTE = (
    "Out-of-market streams: ESPN+ (US), Sportsnet+ (Canada), NHL.TV (elsewhere). "
    "Local blackouts apply."
)


def broadcast_lines(broadcasts: list[Mapping[str, Any]], away: str, home: str) -> list[str]:
    """One line per country from the API's tvBroadcasts, e.g.
    '🇺🇸 TNT, truTV · CAR: CARNHL'. National networks first, then each team's regional."""
    markets = {"N": "", "H": home, "A": away}
    grouped: dict[str, dict[str, list[str]]] = {}
    for b in sorted(broadcasts, key=lambda b: b.get("sequenceNumber", 0)):
        network = str(b.get("network", "")).strip()
        market = markets.get(b.get("market", ""))
        if not network or market is None:
            continue
        nets = grouped.setdefault(b.get("countryCode", ""), {}).setdefault(market, [])
        if network not in nets:
            nets.append(network)
    lines = []
    order = [*COUNTRY_FLAGS, *sorted(set(grouped) - set(COUNTRY_FLAGS))]
    for country in (c for c in order if c in grouped):
        by_market = grouped[country]
        parts = [
            ", ".join(by_market[m]) if not m else f"{m}: {', '.join(by_market[m])}"
            for m in ("", away, home)
            if m in by_market
        ]
        lines.append(f"{COUNTRY_FLAGS.get(country, country)} " + " · ".join(parts))
    return lines


def pregame_embed(
    away: str,
    home: str,
    start_utc: datetime,
    standings: Mapping[str, StandingRow],
    landing: Mapping[str, Any] | None,
) -> discord.Embed:
    """Pre-game stats: both teams' records, plus landing matchup leaders if present."""
    home_team = BY_ABBREV.get(home)
    embed = discord.Embed(
        title=f"{_team_name(away)} @ {_team_name(home)}",
        description=f"Puck drop <t:{int(start_utc.timestamp())}:t>",
        colour=discord.Colour(home_team.color) if home_team else discord.Colour.default(),
    )
    embed.add_field(name=away, value=team_line(standings.get(away)))
    embed.add_field(name=home, value=team_line(standings.get(home)))

    matchup = (landing or {}).get("matchup") or {}
    if skaters := skater_table(matchup, away, home):
        title = "Skater leaders" + _context(matchup.get("skaterComparison", {}))
        embed.add_field(name=title, value=skaters, inline=False)
    goalies = matchup.get("goalieComparison") or {}
    for abbrev, key in ((away, "awayTeam"), (home, "homeTeam")):
        if lines := goalie_lines(goalies.get(key) or {}):
            embed.add_field(name=f"{abbrev} goalies", value="\n".join(lines), inline=False)

    tv = broadcast_lines((landing or {}).get("tvBroadcasts") or [], away, home)
    embed.add_field(name="📺 Where to watch", value="\n".join([*tv, STREAMING_NOTE]), inline=False)
    return embed
