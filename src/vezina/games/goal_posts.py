"""Which goal messages were posted, and with what content (`goal_posts` table)."""

from __future__ import annotations

from dataclasses import dataclass

from vezina.db import Database


@dataclass(frozen=True)
class GoalPost:
    message_id: int
    signature: str
    gif_url: str | None


async def load(db: Database, game_id: int) -> dict[int, GoalPost]:
    """Posted goals of a game, by NHL eventId."""
    rows = await db.fetchall(
        "SELECT event_id, message_id, signature, gif_url FROM goal_posts WHERE game_id = ?",
        (game_id,),
    )
    return {r["event_id"]: GoalPost(r["message_id"], r["signature"], r["gif_url"]) for r in rows}


async def save(db: Database, game_id: int, event_id: int, post: GoalPost) -> None:
    await db.execute(
        "INSERT INTO goal_posts (game_id, event_id, message_id, signature, gif_url) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (game_id, event_id) DO UPDATE SET "
        "message_id = excluded.message_id, signature = excluded.signature, "
        "gif_url = excluded.gif_url",
        (game_id, event_id, post.message_id, post.signature, post.gif_url),
    )
