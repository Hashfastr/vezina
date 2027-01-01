"""Pure rendering of game-channel messages (no Discord I/O).

The NHL landing `matchup` section is undocumented, so everything read from it
is optional: a missing or malformed section is left out of the embed.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import discord

from vezina.games.brief import FILENAME as BRIEF_FILENAME
from vezina.games.brief import Brief, TeamBrief
from vezina.games.brief import render as render_brief
from vezina.games.card import NO_INVITE, Invite
from vezina.games.live_render import team_colour
from vezina.games.standings import format_pct
from vezina.nhl.models import StandingRow
from vezina.nhl.teams import BY_ABBREV
from vezina.services.emojis import IMAGE_LOGO_DIR as LOGO_DIR
from vezina.services.text import clip

log = logging.getLogger(__name__)
CONTEXT_LABELS = {"last_5_games": "last 5 games", "regular_season": "season"}


def team_name(abbrev: str) -> str:
    """The team's full name ("Toronto Maple Leafs"); the abbreviation when unknown."""
    team = BY_ABBREV.get(abbrev)
    return team.name if team else abbrev


def _section(parent: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
    """`parent[key]` if it is an object, else {} (missing, null or junk)."""
    value = parent.get(key) if isinstance(parent, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _items(parent: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    """The objects in the list `parent[key]`; [] if it is missing or not a list."""
    value = parent.get(key)
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _text(parent: Mapping[str, Any], key: str, fallback: str) -> str:
    """A localised name's text, `parent[key]["default"]`."""
    value = _section(parent, key).get("default")
    return value if isinstance(value, str) else fallback


def _name(player: Mapping[str, Any]) -> str:
    return _text(player, "name", "?")


def _record(row: StandingRow) -> str:
    return f"{row.record} · {row.points} pts"


def _form(row: StandingRow) -> str:
    return f"L10 {row.l10} · Streak {row.streak or '-'}"


def team_line(row: StandingRow | None) -> str:
    return f"{_record(row)}\n{_form(row)}" if row else "No standings yet"


CELL_MAX = 20  # keeps a three-column row narrow enough for mobile


def _cell(text: str) -> str:
    text = text.replace("`", "'")  # a backtick would close the code block
    return clip(text, CELL_MAX)


def skater_rows(matchup: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """('Points', 'S. Aho (9)', 'A. Lafrenière (6)') per leader category (away, home)."""
    rows = []
    for leader in _items(_section(matchup, "skaterComparison"), "leaders"):
        away, home = _section(leader, "awayLeader"), _section(leader, "homeLeader")
        if not (away and home and isinstance(leader.get("category"), str)):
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
    first = _text(player, "firstName", "")
    last = _text(player, "lastName", "?")
    return f"{first[:1]}. {last}" if first else last


def _top_skater(stats: Mapping[str, Any], category: str) -> dict[str, Any] | None:
    skaters = [s for s in _items(stats, "skaters") if isinstance(s.get(category), int)]
    if not skaters:
        return None
    best = max(skaters, key=lambda s: (s[category], -(s.get("gamesPlayed") or 0)))
    return {"name": {"default": _short_name(best)}, "value": best[category]}


def _goalie_leaders(stats: Mapping[str, Any], limit: int = 2) -> list[dict[str, Any]]:
    goalies = sorted(
        _items(stats, "goalies"), key=lambda g: g.get("gamesStarted") or 0, reverse=True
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


def _number(value: Any) -> float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def goalie_rows(side: Mapping[str, Any]) -> list[tuple[str, str, str, str]]:
    """(name, record, GAA, SV%) for each listed goalie; '-' where unknown."""
    rows = []
    for g in _items(side, "leaders"):
        gaa, sv = _number(g.get("gaa")), _number(g.get("savePctg"))
        rows.append(
            (
                _name(g),
                str(g.get("record") or "-"),
                f"{gaa:.2f}" if gaa is not None else "-",
                format_pct(sv),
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
    if not label or not isinstance(label, str):
        return ""
    return f" ({CONTEXT_LABELS.get(label, label.replace('_', ' '))})"


COUNTRY_FLAGS = {"US": "🇺🇸", "CA": "🇨🇦"}
# Official streaming the API doesn't list per game, one per line for the
# out-of-market column of the pre-game image; the last line is the caveat.
# Keep in sync with current NHL rights deals when they change.
OUT_OF_MARKET = ("ESPN+ (US)", "Sportsnet+ (Canada)", "NHL.TV (elsewhere)", "Local blackouts apply")
# the same as one sentence for the text embed
STREAMING_NOTE = f"Out-of-market streams: {', '.join(OUT_OF_MARKET[:-1])}. {OUT_OF_MARKET[-1]}."


COUNTRY_NAMES = {"US": "United States", "CA": "Canada"}


def broadcast_groups(
    broadcasts: Sequence[Mapping[str, Any]], away: str, home: str
) -> list[tuple[str, list[tuple[str, list[str]]]]]:
    """(country code, [(market, networks)]) per country from the API's
    tvBroadcasts: the US, then Canada, then the rest; in each, the national
    networks (market "") first, then the away team's regional, then the home
    team's (market: the team's abbreviation)."""
    markets = {"N": "", "H": home, "A": away}
    grouped: dict[str, dict[str, list[str]]] = {}
    listed = [b for b in broadcasts if isinstance(b, Mapping)]
    for b in sorted(listed, key=lambda b: _number(b.get("sequenceNumber")) or 0):
        network = str(b.get("network") or "").strip()
        market = markets.get(b.get("market") or "")
        if not network or market is None:
            continue
        nets = grouped.setdefault(str(b.get("countryCode") or ""), {}).setdefault(market, [])
        if network not in nets:
            nets.append(network)
    order = [*COUNTRY_FLAGS, *sorted(set(grouped) - set(COUNTRY_FLAGS))]
    return [
        (country, [(m, grouped[country][m]) for m in ("", away, home) if m in grouped[country]])
        for country in order
        if country in grouped
    ]


def broadcast_rows(
    broadcasts: list[Mapping[str, Any]], away: str, home: str
) -> list[tuple[str, str]]:
    """(country code, 'TNT, truTV · CAR: CARNHL') per country (see broadcast_groups)."""
    return [
        (
            country,
            " · ".join(
                ", ".join(nets) if not market else f"{market}: {', '.join(nets)}"
                for market, nets in by_market
            ),
        )
        for country, by_market in broadcast_groups(broadcasts, away, home)
    ]


def watch_lines(broadcasts: Sequence[Mapping[str, Any]], away: str, home: str) -> list[str]:
    """Where to watch, plainly grouped (see broadcast_groups), for /tv and /nextgame:

    **🇺🇸 United States**
    National: TNT, truTV
    Hurricanes (local): CARNHL
    """
    lines = []
    for country, by_market in broadcast_groups(broadcasts, away, home):
        flag = COUNTRY_FLAGS.get(country)
        name = COUNTRY_NAMES.get(country, country or "Elsewhere")
        lines.append(f"**{flag} {name}**" if flag else f"**{name}**")
        for market, nets in by_market:
            label = f"{_common_name(market)} (local)" if market else "National"
            lines.append(f"{label}: {', '.join(nets)}")
    return lines


def watch_text(broadcasts: Sequence[Mapping[str, Any]], away: str, home: str) -> str:
    """watch_lines (or that none are listed yet), then the out-of-market streams."""
    lines = watch_lines(broadcasts, away, home) or ["No TV listings yet."]
    return "\n".join([*lines, "", STREAMING_NOTE])


def _common_name(abbrev: str) -> str:
    team = BY_ABBREV.get(abbrev)
    return team.common_name if team else abbrev


def broadcast_lines(broadcasts: list[Mapping[str, Any]], away: str, home: str) -> list[str]:
    """'🇺🇸 TNT, truTV · CAR: CARNHL' per country (see broadcast_rows)."""
    return [
        f"{COUNTRY_FLAGS.get(country, country)} {text}"
        for country, text in broadcast_rows(broadcasts, away, home)
    ]


def _pregame_header(away: str, home: str, start_utc: datetime) -> discord.Embed:
    """Title, puck drop (a Discord timestamp: each reader's own time zone) and
    the home team's colour."""
    return discord.Embed(
        title=f"{team_name(away)} @ {team_name(home)}",
        description=f"Puck drop <t:{int(start_utc.timestamp())}:t>",
        colour=team_colour(home),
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

    matchup = _section(landing, "matchup")
    if skaters := skater_table(matchup, away, home):
        title = "Skater leaders" + _context(_section(matchup, "skaterComparison"))
        embed.add_field(name=title, value=skaters, inline=False)
    goalies = _section(matchup, "goalieComparison")
    for abbrev, key in ((away, "awayTeam"), (home, "homeTeam")):
        if lines := goalie_lines(_section(goalies, key)):
            embed.add_field(name=f"{abbrev} goalies", value="\n".join(lines), inline=False)

    tv = broadcast_lines(_items(landing or {}, "tvBroadcasts"), away, home)
    embed.add_field(name="📺 Where to watch", value="\n".join([*tv, STREAMING_NOTE]), inline=False)
    return embed


def _team_brief(abbrev: str, row: StandingRow | None, goalies: Mapping[str, Any]) -> TeamBrief:
    team = BY_ABBREV.get(abbrev)
    return TeamBrief(
        abbrev=abbrev,
        name=team_name(abbrev),
        color=team.rgb if team else (0x55, 0x55, 0x55),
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
    matchup = _section(landing, "matchup")
    goalies = _section(matchup, "goalieComparison")
    broadcasts = _items(landing or {}, "tvBroadcasts")
    watch = [f"{country}  {text}" for country, text in broadcast_rows(broadcasts, away, home)]
    return Brief(
        away=_team_brief(away, standings.get(away), _section(goalies, "awayTeam")),
        home=_team_brief(home, standings.get(home), _section(goalies, "homeTeam")),
        leaders_title="Skater leaders" + _context(_section(matchup, "skaterComparison")),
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
    invite: Invite = NO_INVITE,
) -> tuple[discord.Embed, discord.File | None]:
    """The pre-game post: the stats drawn as an image (games.brief; `invite`,
    the server's name and link, at its bottom), with
    only the title and puck drop as text (a Discord timestamp shows each reader
    their own time zone). Falls back to the text embed if drawing fails, and to
    the bare title and puck drop if that fails too: it never raises, so odd
    landing data can't hold up opening the game's channels."""
    try:
        png = render_brief(pregame_brief(away, home, standings, landing), invite)
    except Exception:
        log.exception("pre-game image for %s @ %s failed; posting text", away, home)
        try:
            return pregame_embed(away, home, start_utc, standings, landing), None
        except Exception:
            log.exception("pre-game text for %s @ %s failed too", away, home)
            return _pregame_header(away, home, start_utc), None
    embed = _pregame_header(away, home, start_utc)
    embed.set_image(url=f"attachment://{BRIEF_FILENAME}")
    return embed, discord.File(io.BytesIO(png), filename=BRIEF_FILENAME)
