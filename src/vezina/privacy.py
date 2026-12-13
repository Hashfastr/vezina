"""Retention of departed members' personal data.

A member who leaves keeps their profile for `[privacy] retain_departed_days`
(default 90) so a quick rejoin restores their roles and their age answer (a
minor can't reset it by leaving and rejoining). After that `purge_departed`
removes what the bot stores about them (see its docstring for exactly what).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from vezina.db import Database, utcnow
from vezina.teamgifs.rules import PENDING
from vezina.teammods.store import OPEN


async def mark_left(db: Database, user_id: int) -> None:
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = ?", (utcnow(), user_id))


async def mark_returned(db: Database, user_id: int) -> None:
    await db.execute("UPDATE user_profile SET left_at = NULL WHERE user_id = ?", (user_id,))


# members whose retention ran out; evaluated inside the purge transaction, so a
# member who rejoins (left_at cleared) before it runs is never purged
_DEPARTED = "SELECT user_id FROM user_profile WHERE left_at IS NOT NULL AND left_at < ?"


async def purge_departed(db: Database, left_before: datetime) -> int:
    """Delete what the bot stores about members who left before `left_before`,
    in one transaction; returns how many members were purged.

    - user_profile (age answer, gender, team): deleted, last, since it defines
      who is departed.
    - gender_requests: their own deleted; as the moderator who handled others'
      requests their id is cleared (`handled_by`).
    - nominations (as nominee or nominator) and gif_proposals (as proposer):
      closed/resolved ones are deleted. Open ones are left to finish their
      workflow (nominations close on their own within days; a pending proposal
      awaits a team mod), and their ids are NOT NULL so can't be cleared; they
      are purged by a later run once resolved.
    - team_mods: not touched here; the teammods cog revokes on member leave.
    - mod_reports: deleted. Open policy question: bans also fire
      on_member_remove, so a banned member's reports vanish after the retention
      (and their old report buttons then say "already handled"); whether
      reports about banned members should be kept longer is undecided, and
      the current behaviour is kept until it is.
    - stock_accounts, stock_holdings, stock_trades (the stocks game): deleted.
    - fixed_links (which link-fixer posts were theirs): deleted; the posts stay
      in Discord, like any message they wrote.
    - board_reactions (which posts they reacted to, for #boarding): deleted;
      the posts' counts stay.
    - Mutes (team_mutes, channel_mutes) are moderation records that expire on
      their own and are kept.
    - quarantined_members: kept (like exiled_users), so a quarantined member
      who rejoins is muted again until a moderator ends it.
    """
    cutoff = (left_before.isoformat(),)
    async with db.transaction():
        row = await db.fetchone(f"SELECT COUNT(*) AS n FROM ({_DEPARTED})", cutoff)
        if row is None or not row["n"]:
            return 0
        await db.execute(f"DELETE FROM gender_requests WHERE user_id IN ({_DEPARTED})", cutoff)
        await db.execute(
            f"UPDATE gender_requests SET handled_by = NULL WHERE handled_by IN ({_DEPARTED})",
            cutoff,
        )
        await db.execute(f"DELETE FROM mod_reports WHERE user_id IN ({_DEPARTED})", cutoff)
        for table in ("stock_holdings", "stock_trades", "stock_accounts"):
            await db.execute(f"DELETE FROM {table} WHERE user_id IN ({_DEPARTED})", cutoff)
        await db.execute(f"DELETE FROM fixed_links WHERE author_id IN ({_DEPARTED})", cutoff)
        await db.execute(f"DELETE FROM board_reactions WHERE user_id IN ({_DEPARTED})", cutoff)
        await db.execute(
            f"DELETE FROM nominations WHERE status != ? AND "
            f"(nominee_id IN ({_DEPARTED}) OR nominator_id IN ({_DEPARTED}))",
            (OPEN, *cutoff, *cutoff),
        )
        await db.execute(
            f"DELETE FROM gif_proposals WHERE status != ? AND proposer_id IN ({_DEPARTED})",
            (PENDING, *cutoff),
        )
        await db.execute(f"DELETE FROM user_profile WHERE user_id IN ({_DEPARTED})", cutoff)
        return row["n"]


def departure_changes(
    profiles: Iterable[tuple[int, str | None]], present: Iterable[int]
) -> tuple[list[int], list[int]]:
    """From (user_id, left_at) profile rows and the IDs of current members, which
    profiles to mark as left (absent, not yet marked) and which to mark as
    returned (present but marked). Pure."""
    here, profiles = set(present), list(profiles)
    left = [uid for uid, left_at in profiles if uid not in here and left_at is None]
    returned = [uid for uid, left_at in profiles if uid in here and left_at is not None]
    return left, returned


async def sync_departures(db: Database, present: Iterable[int]) -> tuple[int, int]:
    """Catch up on leaves and rejoins missed while the bot was offline
    (on_member_remove/on_member_join never ran). Returns (marked left, returned)."""
    now = utcnow()
    async with db.transaction():  # one read-then-write: no leave/join in between
        rows = await db.fetchall("SELECT user_id, left_at FROM user_profile")
        left, returned = departure_changes(((r["user_id"], r["left_at"]) for r in rows), present)
        for user_id in left:
            await db.execute(
                "UPDATE user_profile SET left_at = ? WHERE user_id = ? AND left_at IS NULL",
                (now, user_id),
            )
        for user_id in returned:
            await db.execute("UPDATE user_profile SET left_at = NULL WHERE user_id = ?", (user_id,))
    return len(left), len(returned)
