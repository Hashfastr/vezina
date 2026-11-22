"""Retention of departed members' personal data.

A member who leaves keeps their profile for `[privacy] retain_departed_days`
(default 90) so a quick rejoin restores their roles and their age answer (a
minor can't reset it by leaving and rejoining). After that their profile
(age, gender, team), gender requests and moderation reports are deleted.
"""

from __future__ import annotations

from datetime import datetime

from vezina.db import Database, utcnow


async def mark_left(db: Database, user_id: int) -> None:
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = ?", (utcnow(), user_id))


async def mark_returned(db: Database, user_id: int) -> None:
    await db.execute("UPDATE user_profile SET left_at = NULL WHERE user_id = ?", (user_id,))


async def purge_departed(db: Database, left_before: datetime) -> int:
    """Delete everything personal about members who left before `left_before`;
    returns how many members were purged."""
    rows = await db.fetchall(
        "SELECT user_id FROM user_profile WHERE left_at IS NOT NULL AND left_at < ?",
        (left_before.isoformat(),),
    )
    ids = [r["user_id"] for r in rows]
    for user_id in ids:
        for table in ("gender_requests", "mod_reports", "user_profile"):
            await db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    return len(ids)
