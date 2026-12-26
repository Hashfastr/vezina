"""Swear jar persistence: swear_messages (message_id, term) -> count, what each
counted message added, and their sums swear_counts (user_id, term) -> count.

A message's term is counted once (live counting and the /cutover swears
backfill may both see a message) and taken back when the message is deleted.
A member's total is the sum of their rows. The boards leave out members who
left the server (user_profile.left_at set); vezina.privacy purges their rows.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable

from vezina.db import Database
from vezina.swearjar.rules import MessageSwears

_PRESENT = "user_id NOT IN (SELECT user_id FROM user_profile WHERE left_at IS NOT NULL)"


async def record(db: Database, messages: Iterable[MessageSwears]) -> dict[int, int]:
    """Count `messages`' terms not counted yet, in one transaction; returns
    message_id -> counts newly added, for the messages that added any."""
    added: dict[int, int] = {}
    async with db.transaction():
        for m in messages:
            at = m.at.isoformat()
            for term, n in m.counts.items():
                if n <= 0 or not await db.execute_count(
                    "INSERT OR IGNORE INTO swear_messages "
                    "(message_id, channel_id, user_id, term, count, at) VALUES (?, ?, ?, ?, ?, ?)",
                    (m.message_id, m.channel_id, m.user_id, term, n, at),
                ):
                    continue
                # a backfilled older message leaves last_at alone
                await db.execute(
                    "INSERT INTO swear_counts (user_id, term, count, last_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (user_id, term) DO UPDATE SET "
                    "count = count + excluded.count, last_at = MAX(last_at, excluded.last_at)",
                    (m.user_id, term, n, at),
                )
                added[m.message_id] = added.get(m.message_id, 0) + n
    return added


async def count_message(db: Database, message: MessageSwears) -> tuple[int, int]:
    """`record` one message; returns (counts newly added, the member's new
    total), in one transaction."""
    async with db.transaction():
        added = (await record(db, [message])).get(message.message_id, 0)
        return added, await total(db, message.user_id)


async def retract(db: Database, message_ids: Collection[int]) -> int:
    """Take deleted messages' counts back, in one transaction (a member's row
    for a term goes once it reaches 0); returns how many counts were taken
    back: 0 for messages never counted or already taken back."""
    taken: Counter[tuple[int, str]] = Counter()  # (user_id, term) -> counts
    async with db.transaction():
        for message_id in message_ids:  # a bulk delete is at most 100
            rows = await db.fetchall(
                "SELECT user_id, term, count FROM swear_messages WHERE message_id = ?",
                (message_id,),
            )
            for r in rows:
                taken[r["user_id"], r["term"]] += r["count"]
            if rows:
                await db.execute("DELETE FROM swear_messages WHERE message_id = ?", (message_id,))
        for (user_id, term), n in taken.items():
            # deleted first: count must stay > 0
            await db.execute(
                "DELETE FROM swear_counts WHERE user_id = ? AND term = ? AND count <= ?",
                (user_id, term, n),
            )
            await db.execute(
                "UPDATE swear_counts SET count = count - ? WHERE user_id = ? AND term = ?",
                (n, user_id, term),
            )
    return taken.total()


async def retract_channel(db: Database, channel_id: int) -> int:
    """Take back the counts of every message in a deleted thread (Discord
    sends no delete event for its messages), in one transaction; returns how
    many counts were taken back."""
    async with db.transaction():
        rows = await db.fetchall(
            "SELECT DISTINCT message_id FROM swear_messages WHERE channel_id = ?", (channel_id,)
        )
        return await retract(db, [r["message_id"] for r in rows])


async def total(db: Database, user_id: int) -> int:
    row = await db.fetchone(
        "SELECT COALESCE(SUM(count), 0) AS n FROM swear_counts WHERE user_id = ?", (user_id,)
    )
    return row["n"] if row else 0


async def leaders(
    db: Database, limit: int = 10, terms: Collection[str] | None = None
) -> list[tuple[int, int]]:
    """[(user_id, count)] best first (ties by user id), overall or summed over
    `terms`; members who left the server are left out."""
    where, params = _PRESENT, []
    if terms is not None:
        if not terms:
            return []
        where += f" AND term IN ({', '.join('?' * len(terms))})"
        params = list(terms)
    rows = await db.fetchall(
        f"SELECT user_id, SUM(count) AS n FROM swear_counts WHERE {where} "
        "GROUP BY user_id ORDER BY n DESC, user_id LIMIT ?",
        (*params, limit),
    )
    return [(r["user_id"], r["n"]) for r in rows]


async def terms_with_counts(db: Database) -> list[str]:
    """Every term counted for anyone, most counted first (the word autocomplete)."""
    rows = await db.fetchall(
        "SELECT term FROM swear_counts GROUP BY term ORDER BY SUM(count) DESC, term"
    )
    return [r["term"] for r in rows]
