"""Pure rendering of game-channel messages (no Discord I/O).

The NHL landing `matchup` section is undocumented, so everything read from it
is optional: a missing or malformed section is left out of the embed.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import discord

from vezina.games.brief import FILENAME as BRIEF_FILENAME
from vezina.games.brief import Brief, TeamBrief
from vezina.games.brief import render as render_brief
from vezina.nhl.models import StandingRow
from vezina.nhl.teams import BY_ABBREV

log = logging.getLogger(__name__)
# data/logos at the repository root (scripts/fetch_logos.py)
LOGO_DIR = Path(__file__).resolve().parents[3] / "data" / "logos"
CONTEXT_LABELS = {"last_5_games": "last 5 games", "regular_season": "season"}


def _team_name(abbrev: str) -> str:
    team = BY_ABBREV.get(abbrev)
    return team.name if team else abbrev


def _name(player: Mapping[str, Any]) -> str:
    return player.get("name", {}).get("default", "?")


def _record(row: StandingRow) -> str:
    return f"{row.record} · {row.points} pts"


def _form(row: StandingRow) -> str:
    return f"L10 {row.l10} · Streak {row.streak or '-'}"


def team_line(row: StandingRow | None) -> str:
    return f"{_record(row)}\n{_form(row)}" if row else "No standings yet"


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


LEADER_CATEGORIES = ("points", "goals", "assists")


def _short_name(player: Mapping[str, Any]) -> str:
    first = player.get("firstName", {}).get("default", "")
    last = player.get("lastName", {}).get("default", "?")
    return f"{first[:1]}. {last}" if first else last


def _top_skater(stats: Mapping[str, Any], category: str) -> dict[str, Any] | None:
    skaters = [s for s in stats.get("skaters") or [] if isinstance(s.get(category), int)]
    if not skaters:
        return None
    best = max(skaters, key=lambda s: (s[category], -s.get("gamesPlayed", 0)))
    return {"name": {"default": _short_name(best)}, "value": best[category]}


def _goalie_leaders(stats: Mapping[str, Any], limit: int = 2) -> list[dict[str, Any]]:
    goalies = sorted(
        stats.get("goalies") or [], key=lambda g: g.get("gamesStarted", 0), reverse=True
    )
    return [
        {
            "name": {"default": _short_name(g)},
            "record": f"{g.get('wins', 0)}-{g.get('losses', 0)}-{g.get('overtimeLosses', 0)}",
            "gaa": g.get("goalsAgainstAverage"),
            "savePctg": g.get("savePercentage"),
        }
        for g in goalies[:limit]
        if g.get("gamesStarted")
    ]


def season_matchup(away_stats: Mapping[str, Any], home_stats: Mapping[str, Any]) -> dict[str, Any]:
    """A landing-style `matchup` built from both teams' club stats (season leaders).

    The landing drops `matchup` once a game is final, so a replay (/gamesim) puts
    this in its place; it has the same shape, so the pre-game post (pregame_post:
    image or text fallback) renders it unchanged.
    """
    leaders = []
    for category in LEADER_CATEGORIES:
        away, home = _top_skater(away_stats, category), _top_skater(home_stats, category)
        if away and home:
            leaders.append({"category": category, "awayLeader": away, "homeLeader": home})
    return {
        "skaterComparison": {"contextLabel": "regular_season", "leaders": leaders},
        "goalieComparison": {
            "awayTeam": {"leaders": _goalie_leaders(away_stats)},
            "homeTeam": {"leaders": _goalie_leaders(home_stats)},
        },
    }


def goalie_rows(side: Mapping[str, Any]) -> list[tuple[str, str, str, str]]:
    """(name, record, GAA, SV%) for each listed goalie; '-' where unknown."""
    rows = []
    for g in side.get("leaders", []):
        gaa, sv = g.get("gaa"), g.get("savePctg")
        rows.append(
            (
                _name(g),
                g.get("record") or "-",
                f"{gaa:.2f}" if gaa is not None else "-",
                f"{sv:.3f}".lstrip("0") if sv is not None else "-",
            )
        )
    return rows


def goalie_lines(side: Mapping[str, Any]) -> list[str]:
    """'J. Korpisalo · 3-0-0 · 1.67 GAA · .940 SV%' for each listed goalie."""
    lines = []
    for name, record, gaa, sv in goalie_rows(side):
        parts = [name, record if record != "-" else None]
        parts += [f"{gaa} GAA" if gaa != "-" else None, f"{sv} SV%" if sv != "-" else None]
        lines.append(" · ".join(p for p in parts if p))
    return lines


def _context(section: Mapping[str, Any]) -> str:
    label = section.get("contextLabel")
    return f" ({CONTEXT_LABELS.get(label, label.replace('_', ' '))})" if label else ""


COUNTRY_FLAGS = {"US": "🇺🇸", "CA": "🇨🇦"}
# Official streaming the API doesn't list per game, one per line for the
# out-of-market column of the pre-game image; the last line is the caveat.
# Keep in sync with current NHL rights deals when they change.
OUT_OF_MARKET = ("ESPN+ (US)", "Sportsnet+ (Canada)", "NHL.TV (elsewhere)", "Local blackouts apply")
# the same as one sentence for the text embed
STREAMING_NOTE = f"Out-of-market streams: {', '.join(OUT_OF_MARKET[:-1])}. {OUT_OF_MARKET[-1]}."


def broadcast_rows(
    broadcasts: list[Mapping[str, Any]], away: str, home: str
) -> list[tuple[str, str]]:
    """(country code, 'TNT, truTV · CAR: CARNHL') per country from the API's
    tvBroadcasts. National networks first, then each team's regional."""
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
    rows = []
    order = [*COUNTRY_FLAGS, *sorted(set(grouped) - set(COUNTRY_FLAGS))]
    for country in (c for c in order if c in grouped):
        by_market = grouped[country]
        parts = [
            ", ".join(by_market[m]) if not m else f"{m}: {', '.join(by_market[m])}"
            for m in ("", away, home)
            if m in by_market
        ]
        rows.append((country, " · ".join(parts)))
    return rows


def broadcast_lines(broadcasts: list[Mapping[str, Any]], away: str, home: str) -> list[str]:
    """'🇺🇸 TNT, truTV · CAR: CARNHL' per country (see broadcast_rows)."""
    return [
        f"{COUNTRY_FLAGS.get(country, country)} {text}"
        for country, text in broadcast_rows(broadcasts, away, home)
    ]


def _pregame_header(away: str, home: str, start_utc: datetime) -> discord.Embed:
    """Title, puck drop (a Discord timestamp: each reader's own time zone) and
    the home team's colour."""
    home_team = BY_ABBREV.get(home)
    return discord.Embed(
        title=f"{_team_name(away)} @ {_team_name(home)}",
        description=f"Puck drop <t:{int(start_utc.timestamp())}:t>",
        colour=discord.Colour(home_team.color) if home_team else discord.Colour.default(),
    )


def pregame_embed(
    away: str,
    home: str,
    start_utc: datetime,
    standings: Mapping[str, StandingRow],
    landing: Mapping[str, Any] | None,
) -> discord.Embed:
    """Pre-game stats: both teams' records, plus landing matchup leaders if present."""
    embed = _pregame_header(away, home, start_utc)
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


def _team_brief(abbrev: str, row: StandingRow | None, goalies: Mapping[str, Any]) -> TeamBrief:
    team = BY_ABBREV.get(abbrev)
    color = team.color if team else 0x555555
    return TeamBrief(
        abbrev=abbrev,
        name=_team_name(abbrev),
        color=((color >> 16) & 0xFF, (color >> 8) & 0xFF, color & 0xFF),
        record=_record(row) if row else "No standings yet",
        form=_form(row) if row else "",
        goalies=goalie_rows(goalies),
        logo=LOGO_DIR / f"{abbrev}.png",
    )


def pregame_brief(
    away: str,
    home: str,
    standings: Mapping[str, StandingRow],
    landing: Mapping[str, Any] | None,
) -> Brief:
    """Everything the pre-game image shows (see games.brief)."""
    matchup = (landing or {}).get("matchup") or {}
    goalies = matchup.get("goalieComparison") or {}
    broadcasts = (landing or {}).get("tvBroadcasts") or []
    watch = [f"{country}  {text}" for country, text in broadcast_rows(broadcasts, away, home)]
    return Brief(
        away=_team_brief(away, standings.get(away), goalies.get("awayTeam") or {}),
        home=_team_brief(home, standings.get(home), goalies.get("homeTeam") or {}),
        leaders_title="Skater leaders" + _context(matchup.get("skaterComparison", {})),
        leaders=skater_rows(matchup),
        watch=watch,
        out_of_market=OUT_OF_MARKET,
    )


def pregame_post(
    away: str,
    home: str,
    start_utc: datetime,
    standings: Mapping[str, StandingRow],
    landing: Mapping[str, Any] | None,
) -> tuple[discord.Embed, discord.File | None]:
    """The pre-game post: the stats drawn as an image (games.brief), with
    only the title and puck drop as text (a Discord timestamp shows each reader
    their own time zone). Falls back to the text embed if drawing fails."""
    try:
        png = render_brief(pregame_brief(away, home, standings, landing))
    except Exception:
        log.exception("pre-game image for %s @ %s failed; posting text", away, home)
        return pregame_embed(away, home, start_utc, standings, landing), None
    embed = _pregame_header(away, home, start_utc)
    embed.set_image(url=f"attachment://{BRIEF_FILENAME}")
    return embed, discord.File(io.BytesIO(png), filename=BRIEF_FILENAME)
