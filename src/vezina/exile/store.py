"""Who is exiled (table exiled_users).

The ids are also kept in memory once load_cache has run (bot startup), so the
interaction gate (bot.Vezina.guard_interactions) can check every interaction
without a database read. add and remove are the only writers and keep that
copy current; cached_is_exiled answers from it.
"""

from __future__ import annotations

from weakref import WeakKeyDictionary

from vezina.db import Database, utcnow

# the exiled ids per database, once loaded (keyed weakly: a closed database's
# copy goes with it)
_cache: WeakKeyDictionary[Database, set[int]] = WeakKeyDictionary()


async def load_cache(db: Database) -> None:
    """Read the list into memory; run before anything adds or removes."""
    _cache[db] = await exiled_ids(db)


def cached_is_exiled(db: Database, user_id: int) -> bool | None:
    """Whether `user_id` is exiled, from memory; None until load_cache has run."""
    ids = _cache.get(db)
    return None if ids is None else user_id in ids


async def add(db: Database, user_id: int, reason: str, added_by: int | None) -> bool:
    """Exile `user_id`; False if already exiled (the reason is updated)."""
    new = not await is_exiled(db, user_id)
    await db.execute(
        "INSERT INTO exiled_users (user_id, reason, added_by, added_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET reason = excluded.reason",
        (user_id, reason, added_by, utcnow()),
    )
    if (ids := _cache.get(db)) is not None:
        ids.add(user_id)
    return new


async def remove(db: Database, user_id: int) -> bool:
    removed = await db.execute_count("DELETE FROM exiled_users WHERE user_id = ?", (user_id,)) > 0
    if (ids := _cache.get(db)) is not None:
        ids.discard(user_id)
    return removed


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
