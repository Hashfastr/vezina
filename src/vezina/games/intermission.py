"""Intermission countdown for the game voice channel status.

After the 1st or 2nd regulation period ends, the game's voice channel status
counts down `LENGTH` minute by minute (driven by the Live cog), then clears.
Pure helpers plus the few queries on the games.intermission_* columns.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from vezina.db import Database
from vezina.games.events import GameEvent, PeriodEnd
from vezina.games.live_render import period_label
from vezina.nhl.models import PlayByPlay

LENGTH = timedelta(minutes=15)
PERIODS = (1, 2)


def starts_intermission(event: GameEvent) -> bool:
    """Only the 1st and 2nd regulation period ends start a countdown."""
    return isinstance(event, PeriodEnd) and event.period_type == "REG" and event.period in PERIODS


def status_text(period: int, ends: datetime, now: datetime) -> str | None:
    """'⏱️ 1st intermission · 15 min left' (rounded up); None once it's over."""
    left = (ends - now).total_seconds()
    if left <= 0:
        return None
    minutes = math.ceil(left / 60)
    return f"⏱️ {period_label(period, 'REG')} intermission · {minutes} min left"


def ends_from_clock(pbp: PlayByPlay, now: datetime) -> datetime | None:
    """When the intermission ends per the NHL clock (it counts the intermission
    down while `in_intermission`), or None when not in a countdown intermission."""
    clock = pbp.clock
    if clock is None or not clock.in_intermission or clock.period_type != "REG":
        return None
    if clock.period not in PERIODS:
        return None
    mins, _, secs = clock.time_remaining.partition(":")
    if not (mins.isdigit() and secs.isdigit()):
        return None
    return now + timedelta(minutes=int(mins), seconds=int(secs))


@dataclass(frozen=True)
class Countdown:
    game_id: int
    voice_channel_id: int | None
    period: int
    ends: datetime


async def start(db: Database, game_id: int, period: int, ends: datetime) -> None:
    await db.execute(
        "UPDATE games SET intermission_period = ?, intermission_ends = ? WHERE game_id = ?",
        (period, ends.isoformat(), game_id),
    )


async def active(db: Database) -> list[Countdown]:
    rows = await db.fetchall(
        "SELECT game_id, voice_channel_id, intermission_period, intermission_ends FROM games "
        "WHERE intermission_ends IS NOT NULL"
    )
    return [
        Countdown(
            r["game_id"],
            r["voice_channel_id"],
            r["intermission_period"],
            datetime.fromisoformat(r["intermission_ends"]),
        )
        for r in rows
    ]


async def clear(db: Database, game_id: int) -> None:
    await db.execute(
        "UPDATE games SET intermission_period = NULL, intermission_ends = NULL WHERE game_id = ?",
        (game_id,),
    )
