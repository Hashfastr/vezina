"""Persistence for `game_events`: which Discord scheduled event shows which NHL
game (see games.sched_events)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from vezina.db import Database, Row
from vezina.games.sched_events import EventSpec, Tracked
from vezina.games.store import GameRow


def _tracked(r: Row) -> Tracked:
    return Tracked(
        game_id=r["game_id"],
        event_id=r["event_id"],
        start_utc=datetime.fromisoformat(r["start_utc"]),
        fingerprint=r["fingerprint"],
        dismissed=bool(r["dismissed"]),
    )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


async def all_tracked(db: Database) -> list[Tracked]:
    rows = await db.fetchall("SELECT * FROM game_events ORDER BY start_utc, game_id")
    return [_tracked(r) for r in rows]


async def save(db: Database, event_id: int, spec: EventSpec) -> None:
    """Record the event made (or edited) for `spec`'s game and what it says."""
    await db.execute(
        "INSERT INTO game_events (game_id, event_id, start_utc, fingerprint, dismissed) "
        "VALUES (?, ?, ?, ?, 0) ON CONFLICT (game_id) DO UPDATE SET "
        "event_id = excluded.event_id, start_utc = excluded.start_utc, "
        "fingerprint = excluded.fingerprint, dismissed = 0",
        (spec.game_id, event_id, _iso(spec.start), spec.fingerprint),
    )


async def _fetch_in(db: Database, sql: str, game_ids: Iterable[int]) -> list[Row]:
    """The rows `sql` selects for these games: its `{ids}` is filled with one
    placeholder per game, 500 games a query (SQLite caps bound parameters)."""
    ids = list(dict.fromkeys(game_ids))
    rows: list[Row] = []
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        rows += await db.fetchall(sql.format(ids=", ".join("?" * len(chunk))), chunk)
    return rows


async def event_ids(db: Database, game_ids: Iterable[int]) -> dict[int, int]:
    """Game id -> its live scheduled event, for the games that have one."""
    rows = await _fetch_in(
        db,
        "SELECT game_id, event_id FROM game_events "
        "WHERE event_id IS NOT NULL AND game_id IN ({ids})",
        game_ids,
    )
    return {r["game_id"]: r["event_id"] for r in rows}


async def dismiss(db: Database, game_id: int) -> None:
    """The event was deleted or cancelled by hand: never recreate it."""
    await db.execute(
        "UPDATE game_events SET event_id = NULL, dismissed = 1 WHERE game_id = ?", (game_id,)
    )


async def forget(db: Database, game_ids: Iterable[int]) -> None:
    for game_id in game_ids:
        await db.execute("DELETE FROM game_events WHERE game_id = ?", (game_id,))


async def game_rows(db: Database, game_ids: Iterable[int]) -> dict[int, GameRow]:
    """The `games` rows of these games (those the games table knows)."""
    rows = await _fetch_in(db, "SELECT * FROM games WHERE game_id IN ({ids})", game_ids)
    return {r["game_id"]: GameRow.from_row(r) for r in rows}
