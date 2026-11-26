"""Persistence for the `games` table (one row per NHL game the bot tracks)."""

from __future__ import annotations

from collections.abc import Iterable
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
FINISHED = (State.FINAL.value, State.ARCHIVED.value)  # games that are over (replayable)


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


async def in_states(
    db: Database, states: Iterable[str], since: datetime, until: datetime
) -> list[GameRow]:
    """Games in any of `states` starting between `since` and `until`."""
    clause, wanted = _state_in(states)
    rows = await db.fetchall(
        f"SELECT * FROM games WHERE {clause} AND start_utc >= ? AND start_utc <= ? "
        "ORDER BY start_utc, game_id",
        (*wanted, since.isoformat(), until.isoformat()),
    )
    return [GameRow.from_row(r) for r in rows]


async def latest_in_states(db: Database, states: Iterable[str]) -> GameRow | None:
    """The most recently started game in any of `states`."""
    clause, wanted = _state_in(states)
    row = await db.fetchone(
        f"SELECT * FROM games WHERE {clause} ORDER BY start_utc DESC, game_id DESC LIMIT 1",
        tuple(wanted),
    )
    return GameRow.from_row(row) if row else None


def _state_in(states: Iterable[str]) -> tuple[str, list[str]]:
    """'state IN (?, ?)' and its parameters."""
    wanted = list(states)
    return f"state IN ({', '.join('?' * len(wanted))})", wanted


def topic_key(game_id: int) -> str:
    """kv key of the last topic edit of a game's text channel (see cogs/live.py)."""
    return f"topic:{game_id}"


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


async def reset_for_reopen(db: Database, game_id: int) -> None:
    """Make an archived game fresh for /game open: no channels, nothing posted
    (cursor, summary, intermission, live_posts, last topic), as if it were just
    scheduled.
    Otherwise the new channel gets no events (cursor already past them), no
    summary (already marked posted) and edits aimed at the old webhook."""
    async with db.transaction():
        await db.execute(
            "UPDATE games SET state = ?, text_channel_id = NULL, voice_channel_id = NULL, "
            "webhook_url = NULL, final_at = NULL, last_sort_order = -1, summary_posted = 0, "
            "intermission_period = NULL, intermission_ends = NULL WHERE game_id = ?",
            (State.SCHEDULED.value, game_id),
        )
        await db.execute("DELETE FROM live_posts WHERE game_id = ?", (game_id,))
        await db.kv_delete(topic_key(game_id))


async def mark_archived(db: Database, game_id: int) -> None:
    """Archive a game and drop its live_posts (their webhook is gone, so they can't
    be edited any more) and its last topic, in one transaction: never archived
    with stale posts."""
    async with db.transaction():
        await update(db, game_id, state=State.ARCHIVED, webhook_url=None)
        await db.execute("DELETE FROM live_posts WHERE game_id = ?", (game_id,))
        await db.kv_delete(topic_key(game_id))
