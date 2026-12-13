"""Who is quarantined (table quarantined_members), and when to renew. Pure
apart from the database.

Discord timeouts last at most 28 days, so a quarantine is a row here plus a
timeout the cog renews before it runs out (`needs_renewal`), and re-applies when
the member rejoins.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from vezina.db import Database, utcnow

# renew when less than this is left; the renewal loop runs hourly, so a failed
# renewal (Discord down) is retried many times before the timeout lapses
RENEW_BEFORE = timedelta(days=2)


async def add(db: Database, user_id: int, report_id: int | None) -> bool:
    """Quarantine `user_id`; False if they already were (the first report is kept)."""
    sql = (
        "INSERT INTO quarantined_members (user_id, report_id, since) VALUES (?, ?, ?) "
        "ON CONFLICT (user_id) DO NOTHING"
    )
    return await db.execute_count(sql, (user_id, report_id, utcnow())) > 0


async def remove(db: Database, user_id: int) -> bool:
    sql = "DELETE FROM quarantined_members WHERE user_id = ?"
    return await db.execute_count(sql, (user_id,)) > 0


async def lift(db: Database, user_id: int) -> tuple[int, int | None, str] | None:
    """End a quarantine; returns the row removed (for `restore`), None if none."""
    async with db.transaction():
        row = await db.fetchone(
            "SELECT user_id, report_id, since FROM quarantined_members WHERE user_id = ?",
            (user_id,),
        )
        if row is None:
            return None
        await remove(db, user_id)
    return (row["user_id"], row["report_id"], row["since"])


async def restore(db: Database, row: tuple[int, int | None, str]) -> None:
    """Put back a row `lift` removed (the action ending it failed)."""
    sql = (
        "INSERT INTO quarantined_members (user_id, report_id, since) VALUES (?, ?, ?) "
        "ON CONFLICT (user_id) DO NOTHING"
    )
    await db.execute(sql, row)


async def is_quarantined(db: Database, user_id: int) -> bool:
    row = await db.fetchone("SELECT 1 FROM quarantined_members WHERE user_id = ?", (user_id,))
    return row is not None


async def quarantined_ids(db: Database) -> set[int]:
    return {r["user_id"] for r in await db.fetchall("SELECT user_id FROM quarantined_members")}


def needs_renewal(timed_out_until: datetime | None, now: datetime) -> bool:
    """Whether a quarantined member's timeout must be (re)applied now."""
    return timed_out_until is None or timed_out_until - now < RENEW_BEFORE
