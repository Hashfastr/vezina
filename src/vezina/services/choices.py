"""Slash-command autocomplete shared by several cogs."""

from __future__ import annotations

from typing import Any

from discord import app_commands

from vezina.nhl.teams import TEAMS

MAX_CHOICES = 25  # Discord's limit per autocomplete response
CHOICE_NAME_MAX = 100  # Discord's limit on an autocomplete choice's name (and its value)


async def team_autocomplete(_interaction: Any, current: str) -> list[app_commands.Choice[str]]:
    """Teams whose abbreviation or name contains `current`: 'TOR · Toronto Maple Leafs'."""
    text = current.lower()
    hits = [t for t in TEAMS if text in t.abbrev.lower() or text in t.name.lower()]
    return [
        app_commands.Choice(name=f"{t.abbrev} · {t.name}", value=t.abbrev)
        for t in hits[:MAX_CHOICES]
    ]
