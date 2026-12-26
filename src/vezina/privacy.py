"""Retention of departed members' personal data.

A member who leaves keeps their profile for `[privacy] retain_departed_days`
(default 90) so a quick rejoin restores their roles and their minor status (a
minor can't reset it by leaving and rejoining). After that `purge_departed`
removes what the bot stores about them (see its docstring for exactly what).
`wipe_user` (the /debug wipe-user command) removes everything about one user
at once, open items and moderation records too.

`private_roles` names the roles left out of role changes in #mod-log and the activity log.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from vezina.config import Config
from vezina.db import Database, utcnow
from vezina.teamgifs.rules import PENDING
from vezina.teammods.store import OPEN


async def mark_left(db: Database, user_id: int) -> None:
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = ?", (utcnow(), user_id))


async def mark_returned(db: Database, user_id: int) -> None:
    await db.execute("UPDATE user_profile SET left_at = NULL WHERE user_id = ?", (user_id,))


# (table, user column): rows about the user, deleted by purge_departed and wipe_user
PERSONAL_ROWS = (
    ("gender_requests", "user_id"),
    ("mod_reports", "user_id"),
    ("stock_holdings", "user_id"),
    ("stock_trades", "user_id"),
    ("stock_accounts", "user_id"),
    ("parlays", "user_id"),  # their parlay_legs go with them (ON DELETE CASCADE)
    ("swear_counts", "user_id"),
    ("swear_messages", "user_id"),
    ("fixed_links", "author_id"),
    ("board_reactions", "user_id"),
)
# what wipe_user deletes besides: open items, moderation records and the
# profile (last). An open nomination's votes go with it (ON DELETE CASCADE).
# Except _KEPT_WHILE_OPEN.
WIPED_ROWS = (
    *PERSONAL_ROWS,
    ("nomination_votes", "user_id"),
    ("nominations", "nominee_id"),
    ("nominations", "nominator_id"),
    ("gif_proposals", "proposer_id"),
    ("team_mods", "user_id"),
    ("team_mutes", "user_id"),
    ("channel_mutes", "user_id"),
    ("exiled_users", "user_id"),
    ("quarantined_members", "user_id"),
    ("link_check_posts", "author_id"),
    ("user_profile", "user_id"),
)
# WIPED_ROWS rows wipe_user keeps (still naming the user) while this SQL
# condition holds: an open nomination they only made is someone else's election,
# and deleting it would take the other members' votes and leave its poll stuck open
_KEPT_WHILE_OPEN = {("nominations", "nominator_id"): f"status = '{OPEN}'"}
# (table, column) naming the user as the moderator (or member charged) behind
# someone else's row: wipe_user sets it NULL and keeps the row. All nullable.
ATTRIBUTION_COLUMNS = (
    ("gender_requests", "handled_by"),
    ("exiled_users", "added_by"),
    ("link_bans", "banned_by"),
    ("link_allows", "allowed_by"),
    ("link_checks_pending", "charge_member"),
)
# deferred VirusTotal checks only `user_id` posted (no other author's message waits on them)
_ONLY_THEIR_CHECKS = (
    "DELETE FROM link_checks_pending WHERE url IN "
    "(SELECT url FROM link_check_posts WHERE author_id = ?) AND url NOT IN "
    "(SELECT url FROM link_check_posts WHERE author_id != ?)"
)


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
    - parlays and their parlay_legs (bets paid from the stocks wallet; the legs
      by ON DELETE CASCADE): deleted, open ones too (their stake goes with
      the account).
    - swear_counts and swear_messages (the swear jar): deleted; the
      #swear-jar lines stay.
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
        for table, column in PERSONAL_ROWS:
            await db.execute(f"DELETE FROM {table} WHERE {column} IN ({_DEPARTED})", cutoff)
        await db.execute(
            f"UPDATE gender_requests SET handled_by = NULL WHERE handled_by IN ({_DEPARTED})",
            cutoff,
        )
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


async def wipe_user(db: Database, user_id: int) -> dict[str, int]:
    """Delete every row the database holds about `user_id`, in one transaction,
    as if they had never joined: purge_departed's rows (PERSONAL_ROWS) and
    also open nominations of them (one they only made is kept until it closes:
    _KEPT_WHILE_OPEN) and pending gif proposals, nomination votes, team
    moderator seats, mutes, exile, quarantine, the messages of theirs waiting
    on a deferred link check (with the checks only they posted) and the
    profile (WIPED_ROWS). Where they are only the moderator who handled, or
    the member charged for, someone else's row, the column is cleared
    (ATTRIBUTION_COLUMNS). The caller undoes Discord-side state first (mute
    overwrites, team moderator overwrites, a quarantine timeout). Returns
    {table: rows deleted or cleared}, tables with none left out."""
    changed: dict[str, int] = {}

    def count(table: str, n: int) -> None:
        if n:
            changed[table] = changed.get(table, 0) + n

    async with db.transaction():
        count("link_checks_pending", await db.execute_count(_ONLY_THEIR_CHECKS, (user_id, user_id)))
        for table, column in WIPED_ROWS:
            sql = f"DELETE FROM {table} WHERE {column} = ?"
            if (kept := _KEPT_WHILE_OPEN.get((table, column))) is not None:
                sql += f" AND NOT ({kept})"
            count(table, await db.execute_count(sql, (user_id,)))
        for table, column in ATTRIBUTION_COLUMNS:
            sql = f"UPDATE {table} SET {column} = NULL WHERE {column} = ?"
            count(table, await db.execute_count(sql, (user_id,)))
    return changed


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


def private_roles(config: Config) -> set[str]:
    """The age and gender roles: left out of role changes in #mod-log and the activity log."""
    r = config.roles
    return {r.minor, r.male, r.female, r.unspecified, r.women_in_hockey}
