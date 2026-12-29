"""/updates subscriptions: members who get a game's live posts by DM
(cogs.game_updates), stored in `game_updates` (migration 070).

Caps against DM floods: at most MAX_PER_GAME members per game,
MAX_GAMES_PER_MEMBER games per member and MAX_TOTAL subscriptions across all
games at once (every DM goes through one sender, and Discord limits how fast a
bot may open DM channels). A game's rows go when its final post has been sent
(`end`) or, failing that, when it is archived (games.store.mark_archived); a
member's go when they are exiled (`end_member`).
"""

from __future__ import annotations

from vezina.db import Database, utcnow

MAX_PER_GAME = 100  # members getting one game's updates
MAX_GAMES_PER_MEMBER = 3  # games one member gets updates for at once
MAX_TOTAL = 200  # subscriptions across all games


def cap_refusal(game_members: int, member_games: int, total: int) -> str | None:
    """Why a member can't start a game's updates, or None when they can.
    `game_members`: members already getting this game's; `member_games`:
    games this member already gets; `total`: subscriptions across all games."""
    if member_games >= MAX_GAMES_PER_MEMBER:
        return (
            f"You already get updates for {MAX_GAMES_PER_MEMBER} games. Run `/updates` "
            "in one of their channels to stop those first."
        )
    if game_members >= MAX_PER_GAME:
        return (
            f"This game already sends updates to {MAX_PER_GAME} members, the most it can. "
            "Follow along in this channel instead."
        )
    if total >= MAX_TOTAL:
        return (
            f"Updates already go to {MAX_TOTAL} members across the games, the most the bot "
            "sends. Follow along in this channel instead."
        )
    return None


async def subscribed(db: Database, game_id: int, user_id: int) -> bool:
    row = await db.fetchone(
        "SELECT 1 FROM game_updates WHERE game_id = ? AND user_id = ?", (game_id, user_id)
    )
    return row is not None


async def subscribe(db: Database, game_id: int, user_id: int) -> None:
    await db.execute(
        "INSERT OR IGNORE INTO game_updates (game_id, user_id, created_at) VALUES (?, ?, ?)",
        (game_id, user_id, utcnow()),
    )


async def unsubscribe(db: Database, game_id: int, user_id: int) -> bool:
    """Stop one member's updates for a game; False if they weren't getting them."""
    n = await db.execute_count(
        "DELETE FROM game_updates WHERE game_id = ? AND user_id = ?", (game_id, user_id)
    )
    return n > 0


async def subscribers(db: Database, game_id: int) -> list[int]:
    """The members getting a game's updates, earliest first."""
    rows = await db.fetchall(
        "SELECT user_id FROM game_updates WHERE game_id = ? ORDER BY created_at, user_id",
        (game_id,),
    )
    return [r["user_id"] for r in rows]


async def all_subscribers(db: Database) -> set[int]:
    """The members getting any game's updates."""
    rows = await db.fetchall("SELECT DISTINCT user_id FROM game_updates")
    return {r["user_id"] for r in rows}


async def game_members(db: Database, game_id: int) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM game_updates WHERE game_id = ?", (game_id,))
    return row["n"] if row else 0


async def member_games(db: Database, user_id: int) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM game_updates WHERE user_id = ?", (user_id,))
    return row["n"] if row else 0


async def total(db: Database) -> int:
    """Subscriptions across all games."""
    row = await db.fetchone("SELECT COUNT(*) AS n FROM game_updates")
    return row["n"] if row else 0


async def end_member(db: Database, user_id: int) -> int:
    """Stop all of a member's updates (exiled); returns how many were stopped."""
    return await db.execute_count("DELETE FROM game_updates WHERE user_id = ?", (user_id,))


async def end(db: Database, game_id: int) -> int:
    """Stop every member's updates for a game; returns how many were stopped."""
    return await db.execute_count("DELETE FROM game_updates WHERE game_id = ?", (game_id,))
