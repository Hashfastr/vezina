"""Gender change requests: a locked gender changes only with moderator approval.

The validation and permission rules at the top are pure; the store helpers
below read and write the `gender_requests` table.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from vezina.db import Database, Row, utcnow
from vezina.onboarding.flow import GENDERS, Profile

PENDING, APPROVED, DENIED, FAILED = "pending", "approved", "denied", "failed"


@dataclass(frozen=True)
class GenderRequest:
    id: int
    user_id: int
    requested: str
    status: str
    message_id: int | None = None
    reason: str | None = None
    handled_by: int | None = None
    created_at: str | None = None


# --- Rules (pure) --------------------------------------------------------------


def validate_request(profile: Profile | None, requested: str, has_pending: bool) -> str | None:
    """Why a request cannot be made, or None if it is fine."""
    if requested not in GENDERS:
        return "Unknown gender."
    if profile is None or profile.gender is None or profile.onboarded_at is None:
        return "You haven't picked a gender yet. Please finish onboarding in #welcome first."
    if profile.gender == requested:
        return "That is already your profile gender."
    if has_pending:
        return "You already have a pending request. Please wait for a moderator."
    return None


# a pending request is posted to #mod-approvals right after it is saved; one
# still unposted after this long never will be (the bot stopped in between)
UNPOSTED_GRACE = timedelta(minutes=5)


def never_posted(request: GenderRequest, now: datetime) -> bool:
    """Whether a pending request was saved but its #mod-approvals post never made."""
    if request.message_id is not None or request.created_at is None:
        return False
    return now - datetime.fromisoformat(request.created_at) > UNPOSTED_GRACE


# --- Store -----------------------------------------------------------------------

# Same order as the GenderRequest fields.
COLUMNS = "id, user_id, requested, status, message_id, reason, handled_by, created_at"


def _from_row(row: Row) -> GenderRequest:
    return GenderRequest(*row)


async def create(db: Database, user_id: int, requested: str, reason: str | None) -> int:
    return await db.execute(
        "INSERT INTO gender_requests (user_id, requested, reason, created_at) VALUES (?, ?, ?, ?)",
        (user_id, requested, reason, utcnow()),
    )


async def get(db: Database, request_id: int) -> GenderRequest | None:
    row = await db.fetchone(f"SELECT {COLUMNS} FROM gender_requests WHERE id = ?", (request_id,))
    return _from_row(row) if row else None


async def last_request_at(db: Database, user_id: int) -> datetime | None:
    """When the user last made a request moderators saw: a failed one (never
    posted) doesn't count towards the cooldown; a denied one, including one
    whose post a moderator deleted, does."""
    row = await db.fetchone(
        "SELECT MAX(created_at) AS at FROM gender_requests WHERE user_id = ? AND status != ?",
        (user_id, FAILED),
    )
    return datetime.fromisoformat(row["at"]) if row and row["at"] else None


async def pending_for(db: Database, user_id: int) -> GenderRequest | None:
    row = await db.fetchone(
        f"SELECT {COLUMNS} FROM gender_requests WHERE user_id = ? AND status = ? "
        "ORDER BY id DESC LIMIT 1",
        (user_id, PENDING),
    )
    return _from_row(row) if row else None


async def pending_for_message(db: Database, message_id: int) -> GenderRequest | None:
    """The pending request posted as this #mod-approvals message, if any."""
    row = await db.fetchone(
        f"SELECT {COLUMNS} FROM gender_requests WHERE message_id = ? AND status = ?",
        (message_id, PENDING),
    )
    return _from_row(row) if row else None


async def set_message(db: Database, request_id: int, message_id: int) -> None:
    await db.execute(
        "UPDATE gender_requests SET message_id = ? WHERE id = ?", (message_id, request_id)
    )


async def set_status(
    db: Database, request_id: int, status: str, handled_by: int | None = None
) -> bool:
    """Move a pending request to `status`. Returns False if it was not pending,
    so two moderators clicking at once cannot both handle it."""
    changed = await db.execute_count(
        "UPDATE gender_requests SET status = ?, handled_by = ?, handled_at = ? "
        "WHERE id = ? AND status = ?",
        (status, handled_by, utcnow(), request_id, PENDING),
    )
    return changed == 1


async def overrule(db: Database, request_id: int, handled_by: int) -> bool:
    """Approve a denied request after all. Returns False if it is not denied
    (already overruled, say) or the member has asked again since: a newer
    request supersedes it, so two clicks or a stale button change nothing."""
    changed = await db.execute_count(
        "UPDATE gender_requests SET status = ?, handled_by = ?, handled_at = ? "
        "WHERE id = ? AND status = ? AND NOT EXISTS ("
        "  SELECT 1 FROM gender_requests AS newer"
        "  WHERE newer.user_id = gender_requests.user_id AND newer.id > gender_requests.id"
        "  AND newer.status != ?)",
        (APPROVED, handled_by, utcnow(), request_id, DENIED, FAILED),
    )
    return changed == 1
