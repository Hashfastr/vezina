"""Persistence for /skrum: single-channel mutes and the #skrum webhook URL."""

from __future__ import annotations

from datetime import datetime

from vezina.db import Database

WEBHOOK_KEY = "skrum_webhook_url"


async def set_mute(db: Database, channel_id: int, user_id: int, expires_at: datetime) -> None:
    """Insert or extend a channel mute; a re-mute never shortens it (later expiry wins)."""
    await db.execute(
        "INSERT INTO channel_mutes (channel_id, user_id, expires_at) VALUES (?, ?, ?) "
        "ON CONFLICT (channel_id, user_id) DO UPDATE SET expires_at = CASE "
        "WHEN julianday(excluded.expires_at) > julianday(channel_mutes.expires_at) "
        "THEN excluded.expires_at ELSE channel_mutes.expires_at END",
        (channel_id, user_id, expires_at.isoformat()),
    )


async def all_mutes(db: Database) -> list[tuple[int, int, str]]:
    rows = await db.fetchall("SELECT channel_id, user_id, expires_at FROM channel_mutes")
    return [(r["channel_id"], r["user_id"], r["expires_at"]) for r in rows]


async def remove_mute(db: Database, channel_id: int, user_id: int) -> None:
    await db.execute(
        "DELETE FROM channel_mutes WHERE channel_id = ? AND user_id = ?", (channel_id, user_id)
    )


async def active_channels(db: Database, user_id: int, now: datetime) -> set[int]:
    """Channels where `user_id` has an unexpired channel mute."""
    rows = await db.fetchall(
        "SELECT channel_id, expires_at FROM channel_mutes WHERE user_id = ?", (user_id,)
    )
    return {r["channel_id"] for r in rows if datetime.fromisoformat(r["expires_at"]) > now}
