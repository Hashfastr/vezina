"""Persistence for the link fixer: which bot messages are fixed-link posts."""

from __future__ import annotations

from collections.abc import Iterable

from vezina.db import Database, utcnow


def webhook_key(channel_id: int) -> str:
    return f"linkfix_webhook:{channel_id}"


async def add(
    db: Database, message_id: int, original_id: int, channel_id: int, author_id: int
) -> None:
    await db.execute(
        "INSERT OR REPLACE INTO fixed_links "
        "(message_id, original_id, channel_id, author_id, created_at) VALUES (?, ?, ?, ?, ?)",
        (message_id, original_id, channel_id, author_id, utcnow()),
    )


async def author_of(db: Database, message_id: int) -> int | None:
    """Who posted the original a fixed-link message stands for, or None if it isn't one."""
    row = await db.fetchone("SELECT author_id FROM fixed_links WHERE message_id = ?", (message_id,))
    return row["author_id"] if row else None


async def remove(db: Database, message_ids: Iterable[int]) -> None:
    await db.executemany(
        "DELETE FROM fixed_links WHERE message_id = ?", [(i,) for i in message_ids]
    )


async def posts_for(db: Database, original_ids: Iterable[int]) -> list[tuple[int, int]]:
    """(message_id, channel_id) of the fixed-link posts made for these originals."""
    ids = list(original_ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = await db.fetchall(
        f"SELECT message_id, channel_id FROM fixed_links WHERE original_id IN ({marks})", ids
    )
    return [(r["message_id"], r["channel_id"]) for r in rows]


async def repost_originals(db: Database, message_ids: Iterable[int]) -> dict[int, int]:
    """{message_id: original_id} for those of `message_ids` that are fixed-link posts."""
    ids = list(message_ids)
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = await db.fetchall(
        f"SELECT message_id, original_id FROM fixed_links WHERE message_id IN ({marks})", ids
    )
    return {r["message_id"]: r["original_id"] for r in rows}


async def repost_authors(db: Database, message_ids: Iterable[int]) -> dict[int, int]:
    """{message_id: author_id} for those of `message_ids` that are fixed-link posts."""
    ids = list(message_ids)
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = await db.fetchall(
        f"SELECT message_id, author_id FROM fixed_links WHERE message_id IN ({marks})", ids
    )
    return {r["message_id"]: r["author_id"] for r in rows}
