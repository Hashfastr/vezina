"""Team-moderator persistence (team_mods, nominations, nomination_votes,
team_mutes) and lookups.

Other features (scoped mutes, GIF proposals) use may_moderate, is_team_mod,
team_mods_for and team_for_channel to check team-moderator rights.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import discord

from vezina import names
from vezina.db import Database
from vezina.nhl.teams import TEAMS, Team
from vezina.teammods.channels import holds_team

OPEN = "open"
CLOSED_STATUSES = ("passed", "failed", "vetoed", "appointed")  # appointed: by server mods


@dataclass(frozen=True)
class Nomination:
    id: int
    team: str
    nominee_id: int
    nominator_id: int
    channel_id: int | None
    message_id: int | None
    closes_at: str
    status: str
    created_at: str | None = None
    vote_buttons: bool = False  # votes in nomination_votes (else legacy ✅/❌ reactions)


def _nomination(row: Any) -> Nomination:
    fields = {k: row[k] for k in Nomination.__dataclass_fields__}
    return Nomination(**{**fields, "vote_buttons": bool(fields["vote_buttons"])})


@dataclass(frozen=True)
class TeamMod:
    """A team_mods row. fan_bound: elected, or appointed for the team whose role
    they hold, and revoked when they drop it; else a cross-team appointment by
    the server moderators that survives team-role changes."""

    team: str
    user_id: int
    fan_bound: bool = True


def _team_mod(row: Any) -> TeamMod:
    return TeamMod(row["team"], row["user_id"], bool(row["fan_bound"]))


async def get_team_mod(db: Database, user_id: int, team_abbrev: str) -> TeamMod | None:
    row = await db.fetchone(
        "SELECT * FROM team_mods WHERE team = ? AND user_id = ?", (team_abbrev, user_id)
    )
    return _team_mod(row) if row else None


async def is_team_mod(db: Database, user_id: int, team_abbrev: str) -> bool:
    return await get_team_mod(db, user_id, team_abbrev) is not None


async def may_moderate(db: Database, member: Any, team: Team) -> bool:
    """Whether `member` has `team`'s moderator rights now: a cross-team mod always,
    a fan-bound one only while holding the team role (it is self-assigned and can
    be swapped before on_member_update revokes the row)."""
    mod = await get_team_mod(db, member.id, team.abbrev)
    return mod is not None and (not mod.fan_bound or holds_team(member, team))


async def is_any_team_mod(db: Database, user_id: int) -> bool:
    row = await db.fetchone("SELECT 1 FROM team_mods WHERE user_id = ?", (user_id,))
    return row is not None


async def team_mods_for(db: Database, team_abbrev: str) -> list[int]:
    rows = await db.fetchall(
        "SELECT user_id FROM team_mods WHERE team = ? ORDER BY user_id", (team_abbrev,)
    )
    return [r["user_id"] for r in rows]


async def all_team_mods(db: Database) -> list[TeamMod]:
    """Every row, ordered by team then user."""
    rows = await db.fetchall("SELECT * FROM team_mods ORDER BY team, user_id")
    return [_team_mod(r) for r in rows]


async def add_team_mod(
    db: Database, user_id: int, team_abbrev: str, fan_bound: bool = True
) -> None:
    """Insert the row; an existing one (and its fan_bound) is kept as it is."""
    await db.execute(
        "INSERT OR IGNORE INTO team_mods (team, user_id, fan_bound) VALUES (?, ?, ?)",
        (team_abbrev, user_id, int(fan_bound)),
    )


async def remove_team_mod(db: Database, user_id: int, team_abbrev: str) -> bool:
    """Delete the row; True if one existed (only one of two concurrent calls wins)."""
    sql = "DELETE FROM team_mods WHERE team = ? AND user_id = ?"
    return await db.execute_count(sql, (team_abbrev, user_id)) > 0


async def has_open_nomination(db: Database, user_id: int) -> bool:
    row = await db.fetchone(
        "SELECT 1 FROM nominations WHERE nominee_id = ? AND status = ?", (user_id, OPEN)
    )
    return row is not None


async def create_nomination(
    db: Database,
    team_abbrev: str,
    nominee_id: int,
    nominator_id: int,
    closes: datetime,
    now: datetime | None = None,
) -> int:
    """Insert an open nomination closing at `closes`; returns its id.
    Raises sqlite3.IntegrityError if the nominee already has one open."""
    now = now or datetime.now(UTC)
    return await db.execute(
        "INSERT INTO nominations "
        "(team, nominee_id, nominator_id, closes_at, status, created_at, vote_buttons) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (team_abbrev, nominee_id, nominator_id, closes.isoformat(), OPEN, now.isoformat()),
    )


async def open_nominations_by(db: Database, nominator_id: int) -> int:
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM nominations WHERE nominator_id = ? AND status = ?",
        (nominator_id, OPEN),
    )
    return row["n"] if row else 0  # COUNT(*) always yields a row


async def election_profiles(db: Database, user_ids: list[int]) -> dict[int, Any]:
    """user_profile rows (onboarded_at, is_minor, team, team_since) by user id."""
    if not user_ids:
        return {}
    marks = ",".join("?" * len(user_ids))
    rows = await db.fetchall(
        "SELECT user_id, onboarded_at, is_minor, team, team_since FROM user_profile "
        f"WHERE user_id IN ({marks})",
        user_ids,
    )
    return {r["user_id"]: r for r in rows}


async def set_poll_message(db: Database, nomination_id: int, channel_id: int, message_id: int):
    await db.execute(
        "UPDATE nominations SET channel_id = ?, message_id = ? WHERE id = ?",
        (channel_id, message_id, nomination_id),
    )


async def open_nomination_of(db: Database, nominee_id: int) -> Nomination | None:
    row = await db.fetchone(
        "SELECT * FROM nominations WHERE nominee_id = ? AND status = ?", (nominee_id, OPEN)
    )
    return _nomination(row) if row else None


async def get_nomination(db: Database, nomination_id: int) -> Nomination | None:
    row = await db.fetchone("SELECT * FROM nominations WHERE id = ?", (nomination_id,))
    return _nomination(row) if row else None


async def due_nominations(db: Database, now: datetime | None = None) -> list[Nomination]:
    """Open nominations whose poll has closed."""
    rows = await db.fetchall(
        "SELECT * FROM nominations WHERE status = ? AND closes_at <= ? ORDER BY id",
        (OPEN, (now or datetime.now(UTC)).isoformat()),
    )
    return [_nomination(r) for r in rows]


async def set_status(db: Database, nomination_id: int, status: str, current: str = OPEN) -> bool:
    """Close an open nomination. Claim-once: only succeeds (True) while it still
    has status `current` (open by default), so a veto and the closing poll can't
    both apply."""
    if status not in CLOSED_STATUSES:
        raise ValueError(f"unknown nomination status: {status}")
    sql = "UPDATE nominations SET status = ? WHERE id = ? AND status = ?"
    return await db.execute_count(sql, (status, nomination_id, current)) > 0


async def open_nomination_for_message(db: Database, message_id: int) -> Nomination | None:
    """The open nomination whose poll is `message_id`, if any."""
    row = await db.fetchone(
        "SELECT * FROM nominations WHERE message_id = ? AND status = ?", (message_id, OPEN)
    )
    return _nomination(row) if row else None


async def cast_vote(
    db: Database, nomination_id: int, user_id: int, approve: bool, now: datetime | None = None
) -> bool:
    """Record (or change) `user_id`'s vote; False if the nomination isn't open or
    its poll has closed (the closing loop runs every few minutes; a vote cast after
    the announced close must not count)."""
    sql = (
        "INSERT INTO nomination_votes (nomination_id, user_id, approve, voted_at) "
        "SELECT id, ?, ?, ? FROM nominations WHERE id = ? AND status = ? AND closes_at > ? "
        "ON CONFLICT (nomination_id, user_id) DO UPDATE SET "
        "approve = excluded.approve, voted_at = excluded.voted_at"
    )
    stamp = (now or datetime.now(UTC)).isoformat()
    params = (user_id, int(approve), stamp, nomination_id, OPEN, stamp)
    return await db.execute_count(sql, params) > 0


async def votes(db: Database, nomination_id: int) -> tuple[set[int], set[int]]:
    """(approving, rejecting) voter ids of a nomination."""
    rows = await db.fetchall(
        "SELECT user_id, approve FROM nomination_votes WHERE nomination_id = ?", (nomination_id,)
    )
    yes = {r["user_id"] for r in rows if r["approve"]}
    return yes, {r["user_id"] for r in rows} - yes


async def clear_votes(db: Database, nomination_id: int) -> None:
    """Forget who voted once a poll is decided (the tally is announced)."""
    await db.execute("DELETE FROM nomination_votes WHERE nomination_id = ?", (nomination_id,))


def team_for_category_name(name: str | None) -> Team | None:
    return next((t for t in TEAMS if names.team_category(t) == name), None)


def team_for_channel(channel: Any) -> Team | None:
    """The team whose category contains `channel` (or a thread's parent), else
    None. A thread whose parent isn't cached has no team (Thread.category would
    raise, so it is never read)."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    category = getattr(channel, "category", None)
    return team_for_category_name(getattr(category, "name", None))


@dataclass(frozen=True)
class TeamMute:
    team: str
    user_id: int
    expires_at: str
    by_server_mod: bool = False


def _mute(row: Any) -> TeamMute:
    return TeamMute(row["team"], row["user_id"], row["expires_at"], bool(row["by_server_mod"]))


async def set_mute(
    db: Database, team_abbrev: str, user_id: int, expires_at: datetime, by_server_mod=False
) -> TeamMute:
    """Insert or extend a team mute; returns the mute as stored. A re-mute never
    shortens it (the later expiry wins), and once a server moderator imposed it, it
    stays theirs (a team moderator extending it doesn't make it liftable by team mods)."""
    await db.execute(
        "INSERT INTO team_mutes (team, user_id, expires_at, by_server_mod) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (team, user_id) DO UPDATE SET expires_at = CASE "
        "WHEN julianday(excluded.expires_at) > julianday(team_mutes.expires_at) "
        "THEN excluded.expires_at ELSE team_mutes.expires_at END, "
        "by_server_mod = MAX(team_mutes.by_server_mod, excluded.by_server_mod)",
        (team_abbrev, user_id, expires_at.isoformat(), int(by_server_mod)),
    )
    mute = await get_mute(db, team_abbrev, user_id)
    if mute is None:  # pragma: no cover - the upsert above guarantees a row
        raise RuntimeError("team mute vanished after upsert")
    return mute


async def get_mute(db: Database, team_abbrev: str, user_id: int) -> TeamMute | None:
    row = await db.fetchone(
        "SELECT * FROM team_mutes WHERE team = ? AND user_id = ?", (team_abbrev, user_id)
    )
    return _mute(row) if row else None


async def all_mutes(db: Database) -> list[TeamMute]:
    rows = await db.fetchall("SELECT * FROM team_mutes ORDER BY team, user_id")
    return [_mute(r) for r in rows]


async def remove_mute(db: Database, team_abbrev: str, user_id: int) -> bool:
    """Delete the mute row; True if one existed."""
    sql = "DELETE FROM team_mutes WHERE team = ? AND user_id = ?"
    return await db.execute_count(sql, (team_abbrev, user_id)) > 0
