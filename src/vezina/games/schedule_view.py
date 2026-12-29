"""What /schedule and /nextgame show (pure: no Discord I/O).

/schedule, in a team's channel: that team's next games. Elsewhere: every game in
the next two days. Times are Discord timestamps, so each reader sees their own
time zone. /nextgame: one team's next game, its date and time in Eastern time
(the NHL's) with a Discord relative timestamp beside it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from vezina.games.lifecycle import EASTERN
from vezina.games.sched_events import event_location
from vezina.nhl.models import FINAL_STATES, LIVE_STATES, ScheduledGame

TEAM_GAMES = 5
LEAGUE_WINDOW = timedelta(days=2)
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


def next_game(games: Iterable[ScheduledGame], now: datetime) -> ScheduledGame | None:
    """The team's next game: the one on now if any, else the soonest to come."""
    upcoming = next_team_games(games, now, 1)
    return upcoming[0] if upcoming else None


def eastern_text(start: datetime) -> str:
    """'Sat Dec 12, 7:00 PM ET'."""
    when = start.astimezone(EASTERN)
    return f"{when:%a %b} {when.day}, {when.strftime('%I:%M %p').lstrip('0')} ET"


def next_game_lines(
    game: ScheduledGame, team: str, label: Callable[[str], str], event_url: str | None
) -> list[str]:
    """/nextgame's lines for `team`'s game (`label` names the opponent):

    Home vs <emoji> Minnesota Wild
    📅 Sat Dec 12, 7:00 PM ET (<t:…:R>)
    📍 Lenovo Center, Raleigh, NC           (only when the venue is known)
    🗓️ [Discord event](…)                  (only when the bot made one)
    """
    home = game.home == team
    opponent = game.away if home else game.home
    lines = [f"{'Home vs' if home else 'Away at'} {label(opponent)}"]
    when = eastern_text(game.start_utc)
    if game.postponed:
        lines.append(f"📅 Postponed (was {when})")
    elif game.state in LIVE_STATES:
        lines.append(f"🔴 Live now (started {when})")
    else:
        lines.append(f"📅 {when} (<t:{int(game.start_utc.timestamp())}:R>)")
    if game.venue.strip():
        lines.append(f"📍 {event_location(game)}")
    if event_url is not None:
        lines.append(f"🗓️ [Discord event]({event_url})")
    return lines
