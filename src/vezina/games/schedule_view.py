"""What /schedule shows (pure: no Discord I/O).

In a team's channel: that team's next games. Elsewhere: every game in the next
two days. Times are Discord timestamps, so each reader sees their own time zone.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from vezina.nhl.models import FINAL_STATES, ScheduledGame

TEAM_GAMES = 5
LEAGUE_WINDOW = timedelta(days=2)
LIVE_STATES = frozenset({"LIVE", "CRIT"})
# a game that started up to this long ago may still be on (not final yet)
STARTED_GRACE = timedelta(hours=4)


def _upcoming(games: Iterable[ScheduledGame], now: datetime) -> list[ScheduledGame]:
    """Games still to play or in progress, soonest first (postponed ones too:
    they are labelled, not hidden)."""
    return sorted(
        (g for g in games if g.state not in FINAL_STATES and g.start_utc >= now - STARTED_GRACE),
        key=lambda g: g.start_utc,
    )


def next_team_games(
    games: Iterable[ScheduledGame], now: datetime, count: int = TEAM_GAMES
) -> list[ScheduledGame]:
    return _upcoming(games, now)[:count]


def next_league_games(
    games: Iterable[ScheduledGame], now: datetime, window: timedelta = LEAGUE_WINDOW
) -> list[ScheduledGame]:
    return [g for g in _upcoming(games, now) if g.start_utc < now + window]


def _when(game: ScheduledGame) -> str:
    if game.postponed:
        return f"~~<t:{int(game.start_utc.timestamp())}:f>~~ postponed"
    if game.state in LIVE_STATES:
        return "🔴 Live now"
    ts = int(game.start_utc.timestamp())
    return f"<t:{ts}:f> (<t:{ts}:R>)"


def team_line(game: ScheduledGame, team: str, label: Callable[[str], str]) -> str:
    """'<t:…> · vs <emoji> MIN' (home) or '… · @ <emoji> MIN' (away)."""
    home = game.home == team
    opponent = game.away if home else game.home
    return f"{_when(game)} · {'vs' if home else '@'} {label(opponent)}"


def league_line(game: ScheduledGame, label: Callable[[str], str]) -> str:
    """'<emoji> MIN @ <emoji> CHI · <t:…>'."""
    return f"{label(game.away)} @ {label(game.home)} · {_when(game)}"
