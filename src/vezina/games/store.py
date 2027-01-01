"""Persistence for the `games` table (one row per NHL game the bot tracks), and
each game's last text channel topic (kv, see cogs/live.py)."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from vezina.db import Database, Row
from vezina.games.lifecycle import State
from vezina.nhl.models import PRE_GAME_STATES, ScheduledGame

# Columns `update` may change. last_sort_order belongs to the live-events feature.
UPDATABLE = frozenset({"state", "text_channel_id", "voice_channel_id", "webhook_url", "final_at"})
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
    game_type: int | None = None  # the NHL gameType (nhl.models.REGULAR_SEASON); None: unknown
    summary_posted: bool = False  # the game summary posted (or given up on)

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
            summary_posted=bool(r["summary_posted"]),
            game_type=r["game_type"],
        )


def rescheduled(row: GameRow | None, game: ScheduledGame) -> bool:
    """True if `row` was archived without being played (postponed after its
    channels opened) and the NHL now lists it again, to be played at a new time:
    the game keeps its id when it is rescheduled."""
    return (
        row is not None
        and row.state == State.ARCHIVED
        and row.final_at is None
        and game.state in PRE_GAME_STATES
        and not game.postponed
        and game.start_utc != row.start_utc
    )


async def upsert(db: Database, game: ScheduledGame) -> None:
    """Insert a scheduled game, or refresh its teams/start time/game type (a known
    type is never cleared by a response without one). State is kept, except that
    a postponed game archived before it was played is made fresh again
    (reset_for_reopen) once it is rescheduled, so it opens on its new date."""
    if rescheduled(await get(db, game.id), game):
        await reset_for_reopen(db, game.id)
    await db.execute(
        "INSERT INTO games (game_id, away, home, start_utc, state, game_type) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (game_id) DO UPDATE SET away = excluded.away, home = excluded.home, "
        "start_utc = excluded.start_utc, "
        "game_type = COALESCE(excluded.game_type, games.game_type)",
        (
            game.id,
            game.away,
            game.home,
            _sql_value(game.start_utc),
            State.SCHEDULED.value,
            game.game_type,
        ),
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


async def with_voice_channel(db: Database) -> list[GameRow]:
    """Games still holding the id of a voice channel (games got one before 1.2)."""
    rows = await db.fetchall(
        "SELECT * FROM games WHERE voice_channel_id IS NOT NULL ORDER BY game_id"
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
        (*wanted, _sql_value(since), _sql_value(until)),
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


async def load_topic(db: Database, game_id: int) -> tuple[str | None, datetime | None]:
    """The last topic set for a game and when, persisted so Discord's channel-edit
    limit (2 per 10 minutes) holds across restarts too."""
    raw = await db.kv_get(topic_key(game_id))
    if not raw:
        return None, None
    try:
        data = json.loads(raw)
        return data["text"], datetime.fromisoformat(data["at"])
    except (ValueError, KeyError, TypeError):  # a corrupt value: as if never set
        return None, None


async def save_topic(db: Database, game_id: int, text: str, at: datetime) -> None:
    await db.kv_set(topic_key(game_id), json.dumps({"text": text, "at": at.isoformat()}))


def _sql_value(value: Any) -> Any:
    if isinstance(value, datetime):
        # one offset for every row: start_utc is compared as text (in_states)
        return value.astimezone(UTC).isoformat()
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
    """Make an archived game fresh when it is rescheduled (upsert): no channels,
    nothing posted (cursor, summary, intermission, live_posts, last topic), as
    if it were just scheduled.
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
    """Archive a game (its webhook and any old voice channel are gone) and drop its
    live_posts (they can't be edited any more), its last topic and any /updates
    subscriptions left (games.updates), in one transaction: never archived with
    stale posts."""
    async with db.transaction():
        await update(db, game_id, state=State.ARCHIVED, webhook_url=None, voice_channel_id=None)
        await db.execute("DELETE FROM live_posts WHERE game_id = ?", (game_id,))
        await db.execute("DELETE FROM game_updates WHERE game_id = ?", (game_id,))
        await db.kv_delete(topic_key(game_id))


async def save_sort_order(db: Database, game_id: int, sort_order: int) -> None:
    """Advance the live-events cursor (cogs/live.py) to `sort_order`."""
    await db.execute(
        # never backwards: a recovered late play (events.missed) sits below the cursor
        "UPDATE games SET last_sort_order = MAX(last_sort_order, ?) WHERE game_id = ?",
        (sort_order, game_id),
    )


async def rewind_sort_order(db: Database, game_id: int, sort_order: int) -> None:
    """Move the cursor back after the NHL renumbered plays below it (events.rebase)."""
    await db.execute(
        "UPDATE games SET last_sort_order = ? WHERE game_id = ?", (sort_order, game_id)
    )


async def game_for_channel(db: Database, channel_id: int) -> int | None:
    """The game whose text channel this is, if any."""
    row = await db.fetchone("SELECT game_id FROM games WHERE text_channel_id = ?", (channel_id,))
    return row["game_id"] if row else None


async def summary_pending(db: Database) -> list[int]:
    """Final games with a webhook whose post-game summary is not posted yet."""
    rows = await db.fetchall(
        "SELECT game_id FROM games WHERE state = ? AND summary_posted = 0 "
        "AND webhook_url IS NOT NULL",
        (State.FINAL.value,),
    )
    return [r["game_id"] for r in rows]


async def mark_summary_posted(db: Database, game_id: int) -> None:
    await db.execute("UPDATE games SET summary_posted = 1 WHERE game_id = ?", (game_id,))
