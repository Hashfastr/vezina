"""/cutover map choices (cutover_map). The legacy_channels table is from when /cutover
hid old channels in Legacy (before 2026-12-14); nothing writes it any more."""

from __future__ import annotations

from vezina.db import Database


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


async def set_team_role(db: Database, role_id: int, team: str) -> None:
    """Map `role_id` onto team `team`, replacing any other role mapped onto it."""
    async with db.transaction():
        await db.execute("DELETE FROM cutover_team_roles WHERE team = ?", (team,))
        await db.execute(
            "INSERT INTO cutover_team_roles (role_id, team) VALUES (?, ?) "
            "ON CONFLICT (role_id) DO UPDATE SET team = excluded.team",
            (role_id, team),
        )


async def remove_team_role(db: Database, role_id: int) -> bool:
    sql = "DELETE FROM cutover_team_roles WHERE role_id = ?"
    return await db.execute_count(sql, (role_id,)) > 0


async def team_role_mapping(db: Database) -> dict[int, str]:
    rows = await db.fetchall("SELECT role_id, team FROM cutover_team_roles")
    return {r["role_id"]: r["team"] for r in rows}
