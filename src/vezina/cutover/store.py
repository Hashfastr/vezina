"""/cutover map choices (cutover_map) and what Legacy channels were (legacy_channels)."""

from __future__ import annotations

from vezina.db import Database, utcnow


async def set_mapping(db: Database, channel_id: int, target: str) -> None:
    """Map `channel_id` onto `target`, replacing any other channel mapped onto it."""
    async with db.transaction():
        await db.execute("DELETE FROM cutover_map WHERE target = ?", (target,))
        await db.execute(
            "INSERT INTO cutover_map (channel_id, target) VALUES (?, ?) "
            "ON CONFLICT (channel_id) DO UPDATE SET target = excluded.target",
            (channel_id, target),
        )


async def remove_mapping(db: Database, channel_id: int) -> bool:
    return await db.execute_count("DELETE FROM cutover_map WHERE channel_id = ?", (channel_id,)) > 0


async def mapping(db: Database) -> dict[int, str]:
    rows = await db.fetchall("SELECT channel_id, target FROM cutover_map")
    return {r["channel_id"]: r["target"] for r in rows}


async def clear_mapping(db: Database, channel_ids: list[int]) -> None:
    await db.executemany(
        "DELETE FROM cutover_map WHERE channel_id = ?", [(c,) for c in channel_ids]
    )


async def remember_legacy(
    db: Database, channel_id: int, name: str, category: str | None, overwrites: str
) -> None:
    """What a channel looked like before Legacy (first move wins: a rerun keeps it)."""
    await db.execute(
        "INSERT INTO legacy_channels (channel_id, name, category, overwrites, moved_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (channel_id) DO NOTHING",
        (channel_id, name, category, overwrites, utcnow()),
    )
