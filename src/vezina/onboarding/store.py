"""user_profile reads and writes used by onboarding (and other features).

Every writer upserts, so callers never need to create the row first.
"""

from __future__ import annotations

from vezina.db import Database, utcnow
from vezina.onboarding.flow import Profile, may_set_gender


async def ensure_profile(db: Database, user_id: int) -> None:
    await db.execute(
        "INSERT INTO user_profile (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
        (user_id,),
    )


async def get_profile(db: Database, user_id: int) -> Profile | None:
    row = await db.fetchone(
        "SELECT user_id, team, is_minor, gender, onboarded_at FROM user_profile WHERE user_id = ?",
        (user_id,),
    )
    if row is None:
        return None
    is_minor = None if row["is_minor"] is None else bool(row["is_minor"])
    return Profile(row["user_id"], row["team"], is_minor, row["gender"], row["onboarded_at"])


async def set_minor(db: Database, user_id: int, is_minor: bool) -> None:
    await ensure_profile(db, user_id)
    await db.execute(
        "UPDATE user_profile SET is_minor = ? WHERE user_id = ?", (int(is_minor), user_id)
    )


async def set_gender(db: Database, user_id: int, gender: str, *, force: bool = False) -> bool:
    """Store the gender. Refuses (returns False) to overwrite an existing one
    unless force=True, which the moderator-approved gender request flow uses."""
    if not may_set_gender(await get_profile(db, user_id), gender, force=force):
        return False
    await ensure_profile(db, user_id)
    await db.execute("UPDATE user_profile SET gender = ? WHERE user_id = ?", (gender, user_id))
    return True


async def complete_onboarding(db: Database, user_id: int) -> None:
    """Mark onboarding finished; keeps the original timestamp if already set."""
    await ensure_profile(db, user_id)
    await db.execute(
        "UPDATE user_profile SET onboarded_at = COALESCE(onboarded_at, ?) WHERE user_id = ?",
        (utcnow(), user_id),
    )
