"""Autocomplete suggestions for game ids: pure, given the games the bot knows
(plus the games-table lookup and Choice wrapping the cogs share)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from discord import app_commands

from vezina.db import Database
from vezina.games import store
from vezina.games.lifecycle import State
from vezina.games.store import GameRow
from vezina.nhl.teams import BY_ABBREV
from vezina.services.choices import MAX_CHOICES

EASTERN = ZoneInfo("America/New_York")  # NHL schedules are read in Eastern time
OPEN_WINDOW = timedelta(days=14)  # openable games this far either side of now
FINISHED_WINDOW = timedelta(days=90)  # replayable games this far back


def game_label(game: GameRow) -> str:
    """'TOR @ MTL · Mon Nov 24 7:00 PM ET · final'."""
    when = game.start_utc.astimezone(EASTERN)
    time = when.strftime("%I:%M %p").lstrip("0")
    return f"{game.away} @ {game.home} · {when:%a %b} {when.day} {time} ET · {game.state}"


def _haystack(game: GameRow) -> str:
    teams = [BY_ABBREV.get(game.away), BY_ABBREV.get(game.home)]
    names = " ".join(t.name for t in teams if t)
    return f"{game.game_id} {game.away} @ {game.home} {game.away}@{game.home} {names}".lower()


def matches(game: GameRow, text: str) -> bool:
    """Every word typed appears in the game's id, abbreviations or team names."""
    hay = _haystack(game)
    return all(word in hay for word in text.lower().split())


def game_choices(
    games: Iterable[GameRow], text: str, now: datetime, finished: bool
) -> list[tuple[str, int]]:
    """(label, game id) suggestions. `finished` games (to replay) run newest
    first; the others (to open) by how close their start is to `now`."""
    hits = [g for g in games if matches(g, text)]
    if finished:
        hits.sort(key=lambda g: g.start_utc, reverse=True)
    else:
        hits.sort(key=lambda g: abs((g.start_utc - now).total_seconds()))
    return [(game_label(g), g.game_id) for g in hits[:MAX_CHOICES]]


async def suggest_games(
    db: Database, text: str, now: datetime, finished: bool
) -> list[tuple[str, int]]:
    """Suggestions from the games table: finished games to replay, or games
    /game open can open (scheduled, or archived to reopen)."""
    if finished:
        states, since, until = store.FINISHED, now - FINISHED_WINDOW, now
    else:
        states = (State.SCHEDULED.value, State.ARCHIVED.value)
        since, until = now - OPEN_WINDOW, now + OPEN_WINDOW
    games = await store.in_states(db, states, since, until)
    return game_choices(games, text, now, finished)


async def game_choices_for(
    db: Database, text: str, finished: bool
) -> list[app_commands.Choice[int]]:
    """suggest_games as of now, as autocomplete choices (/game open, /gamesim start)."""
    found = await suggest_games(db, text, datetime.now(UTC), finished)
    return [app_commands.Choice(name=label, value=gid) for label, gid in found]
