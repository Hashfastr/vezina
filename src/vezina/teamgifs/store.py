"""Persistence for gif_proposals and team_gifs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vezina.db import Database, utcnow
from vezina.games.events import DEFAULT_GIFS, GIF_EVENT_KEYS, GameEvent
from vezina.teamgifs.rules import PENDING, SET


@dataclass(frozen=True)
class Proposal:
    id: int
    team: str
    event: str
    url: str
    proposer_id: int
    status: str
    approval_message_id: int | None
    created_at: str
    kind: str = SET


def _proposal(row: Any) -> Proposal:
    return Proposal(**{k: row[k] for k in Proposal.__dataclass_fields__})


async def create_proposal(
    db: Database, team: str, event: str, url: str, proposer_id: int, kind: str = SET
) -> int:
    """Insert a pending proposal (`kind` SET, or RESET with no url); returns its id."""
    return await db.execute(
        "INSERT INTO gif_proposals (team, event, url, proposer_id, status, created_at, kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (team, event, url, proposer_id, PENDING, utcnow(), kind),
    )


async def get_proposal(db: Database, proposal_id: int) -> Proposal | None:
    row = await db.fetchone("SELECT * FROM gif_proposals WHERE id = ?", (proposal_id,))
    return _proposal(row) if row else None


async def proposal_for_message(db: Database, message_id: int) -> Proposal | None:
    row = await db.fetchone(
        "SELECT * FROM gif_proposals WHERE approval_message_id = ?", (message_id,)
    )
    return _proposal(row) if row else None


async def set_approval_message(db: Database, proposal_id: int, message_id: int) -> None:
    await db.execute(
        "UPDATE gif_proposals SET approval_message_id = ? WHERE id = ?", (message_id, proposal_id)
    )


async def pending_before(db: Database, team: str, event: str, before_id: int) -> list[Proposal]:
    """Pending proposals for (team, event) older than `before_id`, oldest first.
    Only older ones: two proposals made at once must not supersede each other."""
    rows = await db.fetchall(
        "SELECT * FROM gif_proposals WHERE team = ? AND event = ? AND status = ? AND id < ? "
        "ORDER BY id",
        (team, event, PENDING, before_id),
    )
    return [_proposal(r) for r in rows]


async def pending_ids(db: Database) -> set[int]:
    """Ids of all proposals still awaiting a decision."""
    rows = await db.fetchall("SELECT id FROM gif_proposals WHERE status = ?", (PENDING,))
    return {r["id"] for r in rows}


async def resolve(db: Database, proposal_id: int, status: str) -> bool:
    """Move a pending proposal to `status`; False if it was not pending, so each
    proposal is handled exactly once."""
    changed = await db.execute_count(
        "UPDATE gif_proposals SET status = ? WHERE id = ? AND status = ?",
        (status, proposal_id, PENDING),
    )
    return changed == 1


async def set_team_gif(db: Database, team: str, event: str, url: str) -> str | None:
    """Store the team's GIF for `event` (moderators approved these exact bytes:
    reviewed); returns the one it replaced, if any."""
    async with db.transaction():
        previous = await db.fetchone(
            "SELECT url FROM team_gifs WHERE team = ? AND event = ?", (team, event)
        )
        await db.execute(
            "INSERT INTO team_gifs (team, event, url, reviewed) VALUES (?, ?, ?, 1) "
            "ON CONFLICT (team, event) DO UPDATE SET url = excluded.url, reviewed = 1",
            (team, event, url),
        )
    return previous["url"] if previous else None


async def current_gif(db: Database, team: str | None, event_key: str) -> str:
    """The team's approved GIF for `event_key` (one of GIF_EVENT_KEYS), else the
    built-in default. Returns a URL or a local file path (see services.gifs)."""
    default = DEFAULT_GIFS[event_key]
    if team is None:
        return default
    row = await db.fetchone(
        "SELECT url FROM team_gifs WHERE team = ? AND event = ?", (team, event_key)
    )
    return row["url"] if row else default


async def event_gif(db: Database, event: GameEvent) -> str | None:
    """The GIF a live event is posted with (current_gif); None for an event
    posted without one (period starts and ends), whatever team_gifs holds."""
    if event.key not in GIF_EVENT_KEYS:
        return None
    return await current_gif(db, event.team, event.key)


async def gif_in_use(db: Database, url: str) -> bool:
    """Whether any team still uses `url` (a link or stored file path)."""
    return await db.fetchone("SELECT 1 FROM team_gifs WHERE url = ?", (url,)) is not None


async def team_gifs(db: Database, team: str) -> dict[str, str]:
    """Approved GIF url per event for `team`."""
    rows = await db.fetchall("SELECT event, url FROM team_gifs WHERE team = ?", (team,))
    return {r["event"]: r["url"] for r in rows}


async def delete_team_gif(db: Database, team: str, event: str) -> str | None:
    """Remove the team's GIF for `event`; returns the removed one, if any."""
    async with db.transaction():
        previous = await db.fetchone(
            "SELECT url FROM team_gifs WHERE team = ? AND event = ?", (team, event)
        )
        await db.execute("DELETE FROM team_gifs WHERE team = ? AND event = ?", (team, event))
    return previous["url"] if previous else None
