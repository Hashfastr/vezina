"""Reactions and boarding state for #boarding (tables from migration 039)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from vezina.boarding.rules import Stats
from vezina.db import Database, utcnow

_RECOUNT = (
    "UPDATE board_posts SET reactors = "
    "(SELECT COUNT(DISTINCT user_id) FROM board_reactions WHERE message_id = ?) "
    "WHERE message_id = ?"
)


@dataclass(frozen=True)
class Post:
    message_id: int
    channel_id: int
    reactors: int
    boarded: bool
    header_id: int | None
    copy_id: int | None


def _post(row) -> Post:
    return Post(
        row["message_id"],
        row["channel_id"],
        row["reactors"],
        row["boarded_at"] is not None,
        row["header_id"],
        row["copy_id"],
    )


async def get(db: Database, message_id: int) -> Post | None:
    row = await db.fetchone("SELECT * FROM board_posts WHERE message_id = ?", (message_id,))
    return _post(row) if row else None


async def add_reaction(
    db: Database, message_id: int, channel_id: int, user_id: int, emoji: str
) -> Post:
    """Record one reaction; returns the post with its unique-reactor count."""
    async with db.transaction():
        await db.execute(
            "INSERT OR IGNORE INTO board_posts (message_id, channel_id) VALUES (?, ?)",
            (message_id, channel_id),
        )
        await db.execute(
            "INSERT OR IGNORE INTO board_reactions (message_id, user_id, emoji) VALUES (?, ?, ?)",
            (message_id, user_id, emoji),
        )
        await db.execute(_RECOUNT, (message_id, message_id))
        post = await get(db, message_id)
    assert post is not None
    return post


async def remove_reaction(
    db: Database, message_id: int, user_id: int, emoji: str | None = None
) -> None:
    """Forget a reaction (every one of `user_id`'s with no `emoji`)."""
    async with db.transaction():
        if emoji is None:
            await db.execute(
                "DELETE FROM board_reactions WHERE message_id = ? AND user_id = ?",
                (message_id, user_id),
            )
        else:
            await db.execute(
                "DELETE FROM board_reactions WHERE message_id = ? AND user_id = ? AND emoji = ?",
                (message_id, user_id, emoji),
            )
        await db.execute(_RECOUNT, (message_id, message_id))


async def clear_reactions(db: Database, message_id: int, emoji: str | None = None) -> None:
    """A moderator cleared a post's reactions (all, or one emoji's)."""
    async with db.transaction():
        if emoji is None:
            await db.execute("DELETE FROM board_reactions WHERE message_id = ?", (message_id,))
        else:
            await db.execute(
                "DELETE FROM board_reactions WHERE message_id = ? AND emoji = ?",
                (message_id, emoji),
            )
        await db.execute(_RECOUNT, (message_id, message_id))


async def replace_reactions(
    db: Database, message_id: int, channel_id: int, pairs: Iterable[tuple[int, str]]
) -> int:
    """Set a post's reactions to exactly `pairs` (user_id, emoji), as Discord
    reports them; returns the unique-reactor count."""
    pairs = set(pairs)
    async with db.transaction():
        await db.execute(
            "INSERT OR IGNORE INTO board_posts (message_id, channel_id) VALUES (?, ?)",
            (message_id, channel_id),
        )
        await db.execute("DELETE FROM board_reactions WHERE message_id = ?", (message_id,))
        await db.executemany(
            "INSERT INTO board_reactions (message_id, user_id, emoji) VALUES (?, ?, ?)",
            [(message_id, user, emoji) for user, emoji in pairs],
        )
        await db.execute(_RECOUNT, (message_id, message_id))
    return len({user for user, _ in pairs})


async def stats(db: Database, *, excluding: int, since_message_id: int) -> Stats:
    """Unique-reactor counts of every reacted, unboarded post but `excluding`
    posted since `since_message_id` (message ids grow with time)."""
    row = await db.fetchone(
        "SELECT COUNT(*) AS n, COALESCE(SUM(reactors), 0) AS s, "
        "COALESCE(SUM(reactors * reactors), 0) AS q FROM board_posts "
        "WHERE boarded_at IS NULL AND reactors > 0 AND message_id != ? AND message_id >= ?",
        (excluding, since_message_id),
    )
    assert row is not None
    return Stats.from_sums(row["n"], row["s"], row["q"])


async def claim(db: Database, message_id: int) -> bool:
    """Mark the post boarded; False if it already was (another event won)."""
    changed = await db.execute_count(
        "UPDATE board_posts SET boarded_at = ? WHERE message_id = ? AND boarded_at IS NULL",
        (utcnow(), message_id),
    )
    return changed == 1


async def release(db: Database, message_id: int) -> None:
    """Undo a claim whose #boarding posts couldn't be made (a later reaction retries)."""
    await db.execute(
        "UPDATE board_posts SET boarded_at = NULL, header_id = NULL, copy_id = NULL "
        "WHERE message_id = ?",
        (message_id,),
    )


async def set_board_messages(
    db: Database, message_id: int, header_id: int | None, copy_id: int | None
) -> None:
    await db.execute(
        "UPDATE board_posts SET header_id = ?, copy_id = ? WHERE message_id = ?",
        (header_id, copy_id, message_id),
    )


async def forget(db: Database, message_ids: Iterable[int]) -> list[int]:
    """The originals were deleted: drop them from the history and return the
    #boarding message ids that showed them (to delete as well)."""
    ids = list(message_ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    async with db.transaction():
        rows = await db.fetchall(
            f"SELECT header_id, copy_id FROM board_posts WHERE message_id IN ({marks})", ids
        )
        await db.execute(f"DELETE FROM board_reactions WHERE message_id IN ({marks})", ids)
        await db.execute(f"DELETE FROM board_posts WHERE message_id IN ({marks})", ids)
    return [mid for r in rows for mid in (r["header_id"], r["copy_id"]) if mid]


async def prune_reactions(db: Database, before_message_id: int) -> None:
    """Forget who reacted to posts older than the boarding window (message ids
    grow with time); their counts stay in the history."""
    await db.execute("DELETE FROM board_reactions WHERE message_id < ?", (before_message_id,))
