"""Persistence for gif_proposals and team_gifs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vezina.db import Database, utcnow
from vezina.teamgifs.rules import PENDING, REVIEW, SET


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
    Only older ones: two proposals made at once must not supersede each other.
    Re-reviews are left out: a team's proposal (which may be denied) must not
    cancel the review of the GIF in use."""
    rows = await db.fetchall(
        "SELECT * FROM gif_proposals WHERE team = ? AND event = ? AND status = ? AND id < ? "
        "AND kind != ? ORDER BY id",
        (team, event, PENDING, before_id, REVIEW),
    )
    return [_proposal(r) for r in rows]


async def pending_ids(db: Database) -> set[int]:
    """Ids of all proposals still awaiting a decision."""
    rows = await db.fetchall("SELECT id FROM gif_proposals WHERE status = ?", (PENDING,))
    return {r["id"] for r in rows}


async def pending_reviews(db: Database) -> list[Proposal]:
    """Re-reviews still awaiting a decision, oldest first."""
    rows = await db.fetchall(
        "SELECT * FROM gif_proposals WHERE kind = ? AND status = ? ORDER BY id",
        (REVIEW, PENDING),
    )
    return [_proposal(r) for r in rows]


async def resolve(db: Database, proposal_id: int, status: str) -> bool:
    """Move a pending proposal to `status`; False if it was not pending, so each
    proposal is handled exactly once."""
    changed = await db.execute_count(
        "UPDATE gif_proposals SET status = ? WHERE id = ? AND status = ?",
        (status, proposal_id, PENDING),
    )
    return changed == 1


async def set_team_gif(
    db: Database, team: str, event: str, url: str, reviewed: bool = True
) -> str | None:
    """Store the team's GIF for `event` (`reviewed`: moderators approved these
    exact bytes); returns the one it replaced, if any."""
    async with db.transaction():
        previous = await db.fetchone(
            "SELECT url FROM team_gifs WHERE team = ? AND event = ?", (team, event)
        )
        await db.execute(
            "INSERT INTO team_gifs (team, event, url, reviewed) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (team, event) DO UPDATE SET url = excluded.url, "
            "reviewed = excluded.reviewed",
            (team, event, url, int(reviewed)),
        )
    return previous["url"] if previous else None


async def replace_team_gif(
    db: Database, team: str, event: str, expected: str, url: str, reviewed: bool | None = None
) -> bool:
    """Swap the team's GIF for `event` to `url` only if it is still `expected`.
    `reviewed` None keeps the flag (a copy or conversion of the same GIF)."""
    changed = await db.execute_count(
        "UPDATE team_gifs SET url = ?, reviewed = COALESCE(?, reviewed) "
        "WHERE team = ? AND event = ? AND url = ?",
        (url, None if reviewed is None else int(reviewed), team, event, expected),
    )
    return changed == 1


async def all_team_gifs(db: Database) -> list[tuple[str, str, str]]:
    """(team, event, url) of every stored team GIF."""
    rows = await db.fetchall("SELECT team, event, url FROM team_gifs")
    return [(r["team"], r["event"], r["url"]) for r in rows]


async def unreviewed_gifs(db: Database) -> list[tuple[str, str, str]]:
    """(team, event, url) of every GIF whose stored bytes moderators never approved."""
    rows = await db.fetchall(
        "SELECT team, event, url FROM team_gifs WHERE reviewed = 0 ORDER BY team, event"
    )
    return [(r["team"], r["event"], r["url"]) for r in rows]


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


async def delete_team_gif_if(db: Database, team: str, event: str, expected: str) -> bool:
    """Remove the team's GIF for `event` only if it is still `expected`."""
    changed = await db.execute_count(
        "DELETE FROM team_gifs WHERE team = ? AND event = ? AND url = ?", (team, event, expected)
    )
    return changed == 1
