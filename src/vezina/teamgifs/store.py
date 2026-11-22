"""Persistence for gif_proposals and team_gifs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vezina.db import Database, utcnow
from vezina.teamgifs.rules import PENDING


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


def _proposal(row: Any) -> Proposal:
    return Proposal(**{k: row[k] for k in Proposal.__dataclass_fields__})


async def create_proposal(db: Database, team: str, event: str, url: str, proposer_id: int) -> int:
    """Insert a pending proposal; returns its id."""
    return await db.execute(
        "INSERT INTO gif_proposals (team, event, url, proposer_id, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (team, event, url, proposer_id, PENDING, utcnow()),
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


async def pending_for(db: Database, team: str, event: str, exclude_id: int = 0) -> list[Proposal]:
    """Pending proposals for (team, event), oldest first, skipping `exclude_id`."""
    rows = await db.fetchall(
        "SELECT * FROM gif_proposals WHERE team = ? AND event = ? AND status = ? AND id != ? "
        "ORDER BY id",
        (team, event, PENDING, exclude_id),
    )
    return [_proposal(r) for r in rows]


async def resolve(db: Database, proposal_id: int, status: str) -> bool:
    """Move a pending proposal to `status`; False if it was not pending, so each
    proposal is handled exactly once."""
    cur = await db.conn.execute(
        "UPDATE gif_proposals SET status = ? WHERE id = ? AND status = ?",
        (status, proposal_id, PENDING),
    )
    await db.conn.commit()
    return cur.rowcount == 1


async def set_team_gif(db: Database, team: str, event: str, url: str) -> None:
    await db.execute(
        "INSERT INTO team_gifs (team, event, url) VALUES (?, ?, ?) "
        "ON CONFLICT (team, event) DO UPDATE SET url = excluded.url",
        (team, event, url),
    )


async def team_gifs(db: Database, team: str) -> dict[str, str]:
    """Approved GIF url per event for `team`."""
    rows = await db.fetchall("SELECT event, url FROM team_gifs WHERE team = ?", (team,))
    return {r["event"]: r["url"] for r in rows}


async def delete_team_gif(db: Database, team: str, event: str) -> bool:
    """Remove the team's GIF for `event`; True if one existed."""
    cur = await db.conn.execute("DELETE FROM team_gifs WHERE team = ? AND event = ?", (team, event))
    await db.conn.commit()
    return cur.rowcount == 1
