"""Autocomplete suggestions for finished game ids (/gamesim start): pure,
given the games the bot knows (plus the games-table lookup and Choice
wrapping)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from discord import app_commands

from vezina.db import Database
from vezina.games import store
from vezina.games.lifecycle import EASTERN
from vezina.games.store import GameRow
from vezina.nhl.teams import BY_ABBREV
from vezina.services.choices import MAX_CHOICES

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


def game_choices(games: Iterable[GameRow], text: str) -> list[tuple[str, int]]:
    """(label, game id) suggestions, newest first."""
    hits = [g for g in games if matches(g, text)]
    hits.sort(key=lambda g: g.start_utc, reverse=True)
    return [(game_label(g), g.game_id) for g in hits[:MAX_CHOICES]]


async def suggest_games(db: Database, text: str, now: datetime) -> list[tuple[str, int]]:
    """Suggestions from the games table: finished games to replay."""
    games = await store.in_states(db, store.FINISHED, now - FINISHED_WINDOW, now)
    return game_choices(games, text)


async def game_choices_for(db: Database, text: str) -> list[app_commands.Choice[int]]:
    """suggest_games as of now, as autocomplete choices (/gamesim start)."""
    found = await suggest_games(db, text, datetime.now(UTC))
    return [app_commands.Choice(name=label, value=gid) for label, gid in found]
