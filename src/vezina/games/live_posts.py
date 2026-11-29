"""Which goal / power-play messages (and once-only period start/end and game-end
posts) were posted, and with what content
(`live_posts` table), keyed by the event's content fingerprint
(see games.events: Goal.fingerprint, PowerPlay.fingerprint)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from vezina.db import Database


@dataclass(frozen=True)
class LivePost:
    message_id: int
    signature: str
    gif_url: str | None


async def load(db: Database, game_id: int) -> dict[str, LivePost]:
    """Posted events of a game, by fingerprint."""
    rows = await db.fetchall(
        "SELECT fingerprint, message_id, signature, gif_url FROM live_posts WHERE game_id = ?",
        (game_id,),
    )
    return {r["fingerprint"]: LivePost(r["message_id"], r["signature"], r["gif_url"]) for r in rows}


async def save(db: Database, game_id: int, fingerprint: str, post: LivePost) -> None:
    await db.execute(
        "INSERT INTO live_posts (game_id, fingerprint, message_id, signature, gif_url) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (game_id, fingerprint) DO UPDATE SET "
        "message_id = excluded.message_id, signature = excluded.signature, "
        "gif_url = excluded.gif_url",
        (game_id, fingerprint, post.message_id, post.signature, post.gif_url),
    )


async def retire(db: Database, game_id: int, fingerprint: str, post: LivePost) -> None:
    """Move a post off its fingerprint (kept under `<fingerprint>#<message_id>`), so a
    later event with the same fingerprint gets a new message instead of an edit."""
    async with db.transaction():
        await db.execute(
            "DELETE FROM live_posts WHERE game_id = ? AND fingerprint = ?", (game_id, fingerprint)
        )
        await save(db, game_id, f"{fingerprint}#{post.message_id}", post)


async def move(db: Database, game_id: int, moves: Mapping[str, str]) -> None:
    """Re-key posts (old fingerprint -> new) whose event's fingerprint changed in the
    feed (see games.events.rekey); the targets must be free or moving away too."""
    async with db.transaction():
        posts = await load(db, game_id)
        for old in moves:
            await db.execute(
                "DELETE FROM live_posts WHERE game_id = ? AND fingerprint = ?", (game_id, old)
            )
        for old, new in moves.items():
            await save(db, game_id, new, posts[old])
