"""Who is exiled (table exiled_users)."""

from __future__ import annotations

from vezina.db import Database, utcnow


async def add(db: Database, user_id: int, reason: str, added_by: int | None) -> bool:
    """Exile `user_id`; False if already exiled (the reason is updated)."""
    new = not await is_exiled(db, user_id)
    await db.execute(
        "INSERT INTO exiled_users (user_id, reason, added_by, added_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET reason = excluded.reason",
        (user_id, reason, added_by, utcnow()),
    )
    return new


async def remove(db: Database, user_id: int) -> bool:
    return await db.execute_count("DELETE FROM exiled_users WHERE user_id = ?", (user_id,)) > 0


async def is_exiled(db: Database, user_id: int) -> bool:
    row = await db.fetchone("SELECT 1 FROM exiled_users WHERE user_id = ?", (user_id,))
    return row is not None


async def exiled_ids(db: Database) -> set[int]:
    return {r["user_id"] for r in await db.fetchall("SELECT user_id FROM exiled_users")}


async def all_exiled(db: Database) -> list[tuple[int, str, str]]:
    """(user_id, reason, added_at), oldest first."""
    rows = await db.fetchall(
        "SELECT user_id, reason, added_at FROM exiled_users ORDER BY added_at, user_id"
    )
    return [(r["user_id"], r["reason"], r["added_at"]) for r in rows]
