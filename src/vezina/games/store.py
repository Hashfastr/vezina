"""Persistence for the `games` table (one row per NHL game the bot tracks)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from vezina.db import Database, Row
from vezina.games.lifecycle import State
from vezina.nhl.models import ScheduledGame

# Columns `update` may change. last_sort_order belongs to the live-events feature.
UPDATABLE = frozenset(
    {"state", "text_channel_id", "voice_channel_id", "webhook_url", "final_at", "start_utc"}
)


@dataclass(frozen=True)
class GameRow:
    game_id: int
    away: str
    home: str
    start_utc: datetime
    state: str
    text_channel_id: int | None
    voice_channel_id: int | None
    webhook_url: str | None
    last_sort_order: int
    final_at: datetime | None

    @classmethod
    def from_row(cls, r: Row) -> GameRow:
        return cls(
            game_id=r["game_id"],
            away=r["away"],
            home=r["home"],
            start_utc=datetime.fromisoformat(r["start_utc"]),
            state=r["state"],
            text_channel_id=r["text_channel_id"],
            voice_channel_id=r["voice_channel_id"],
            webhook_url=r["webhook_url"],
            last_sort_order=r["last_sort_order"],
            final_at=datetime.fromisoformat(r["final_at"]) if r["final_at"] else None,
        )


async def upsert(db: Database, game: ScheduledGame) -> None:
    """Insert a scheduled game, or refresh its teams/start time. Never touches state."""
    await db.execute(
        "INSERT INTO games (game_id, away, home, start_utc, state) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (game_id) DO UPDATE SET away = excluded.away, home = excluded.home, "
        "start_utc = excluded.start_utc",
        (game.id, game.away, game.home, game.start_utc.isoformat(), State.SCHEDULED.value),
    )


async def get(db: Database, game_id: int) -> GameRow | None:
    row = await db.fetchone("SELECT * FROM games WHERE game_id = ?", (game_id,))
    return GameRow.from_row(row) if row else None


async def list_active(db: Database) -> list[GameRow]:
    """Every game not yet archived, soonest first."""
    rows = await db.fetchall(
        "SELECT * FROM games WHERE state != ? ORDER BY start_utc, game_id",
        (State.ARCHIVED.value,),
    )
    return [GameRow.from_row(r) for r in rows]


def _sql_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, State):
        return value.value
    return value


async def update(db: Database, game_id: int, **fields: Any) -> None:
    """Set the given columns (see UPDATABLE); datetimes are stored as ISO strings."""
    bad = set(fields) - UPDATABLE
    if bad:
        raise ValueError(f"cannot update games columns: {sorted(bad)}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = [_sql_value(v) for v in fields.values()]
    await db.execute(f"UPDATE games SET {assignments} WHERE game_id = ?", (*values, game_id))
