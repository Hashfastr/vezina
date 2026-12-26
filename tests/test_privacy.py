import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from vezina import privacy
from vezina.boarding import store as boarding_store
from vezina.cogs.privacy import Privacy
from vezina.config import Config
from vezina.db import utcnow
from vezina.linkfix import store as linkfix_store
from vezina.onboarding import store as profiles


async def test_departed_members_are_purged_after_the_retention(db):
    await profiles.mark_minor(db, 1)  # left long ago
    await profiles.assume_defaults(db, 2)  # left recently
    await profiles.assume_defaults(db, 3)  # still here
    await db.execute(
        "INSERT INTO mod_reports (user_id, severity, reason, created_at) VALUES (1, 'low', 'x', ?)",
        (utcnow(),),
    )
    await db.execute(
        "INSERT INTO gender_requests (user_id, requested, created_at) VALUES (1, 'male', ?)",
        (utcnow(),),
    )
    old = (datetime.now(UTC) - timedelta(days=100)).isoformat()
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 1", (old,))
    await privacy.mark_left(db, 2)
    await linkfix_store.add(db, 100, 10, 7, 1)
    await linkfix_store.add(db, 200, 20, 7, 2)
    await boarding_store.add_reaction(db, 300, 5, 1, "x")
    await boarding_store.add_reaction(db, 300, 5, 2, "x")

    assert await privacy.purge_departed(db, datetime.now(UTC) - timedelta(days=90)) == 1
    assert await linkfix_store.author_of(db, 100) is None
    assert await linkfix_store.author_of(db, 200) == 2
    who = await db.fetchall("SELECT user_id FROM board_reactions")
    assert [r["user_id"] for r in who] == [2]
    assert await profiles.get_profile(db, 1) is None
    assert await db.fetchall("SELECT * FROM mod_reports") == []
    assert await db.fetchall("SELECT * FROM gender_requests") == []
    assert await profiles.get_profile(db, 2) is not None
    assert await profiles.get_profile(db, 3) is not None


async def test_rejoining_cancels_the_purge(db):
    member: Any = SimpleNamespace(id=1, bot=False)  # duck-typed discord.Member
    guild = SimpleNamespace(chunked=True, members=[member])
    bot: Any = SimpleNamespace(db=db, config=Config(), guilds=[guild])  # guild_id 0: first guild
    cog = Privacy(bot)
    await profiles.mark_minor(db, 1)
    await _departed(db, 2)  # left long ago: purged, so the loop really ran the purge
    await cog.on_member_remove(member)
    assert (await db.fetchone("SELECT left_at FROM user_profile WHERE user_id = 1"))["left_at"]
    await cog.on_member_join(member)
    assert (await db.fetchone("SELECT left_at FROM user_profile WHERE user_id = 1"))[
        "left_at"
    ] is None
    await cog.purge_loop.coro(cog)
    profile = await profiles.get_profile(db, 1)
    assert profile is not None and profile.is_minor is True  # kept: still a member
    assert await profiles.get_profile(db, 2) is None


async def _departed(db, user_id, days_ago=100):
    await profiles.assume_defaults(db, user_id)
    left = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = ?", (left, user_id))


async def _nomination(db, nominee, nominator, status):
    await db.execute(
        "INSERT INTO nominations (team, nominee_id, nominator_id, closes_at, status) "
        "VALUES ('TOR', ?, ?, ?, ?)",
        (nominee, nominator, utcnow(), status),
    )


async def _proposal(db, proposer, status):
    await db.execute(
        "INSERT INTO gif_proposals (team, event, url, proposer_id, status, created_at) "
        "VALUES ('TOR', 'goal', 'https://g', ?, ?, ?)",
        (proposer, status, utcnow()),
    )


async def test_purge_covers_nominations_proposals_and_handlers(db):
    await _departed(db, 1)
    await profiles.assume_defaults(db, 2)  # still here
    await _nomination(db, 1, 2, "passed")  # departed nominee, closed: deleted
    await _nomination(db, 2, 1, "failed")  # departed nominator, closed: deleted
    await _nomination(db, 3, 1, "open")  # still running: kept
    await _nomination(db, 2, 3, "vetoed")  # nobody departed: kept
    await _proposal(db, 1, "approved")  # resolved: deleted
    await _proposal(db, 1, "pending")  # awaiting a team mod: kept
    await _proposal(db, 2, "denied")  # not departed: kept
    await db.execute(
        "INSERT INTO gender_requests (user_id, requested, status, handled_by, created_at) "
        "VALUES (2, 'male', 'approved', 1, ?)",
        (utcnow(),),
    )

    assert await privacy.purge_departed(db, datetime.now(UTC) - timedelta(days=90)) == 1
    noms = await db.fetchall("SELECT nominee_id, nominator_id FROM nominations ORDER BY id")
    assert [tuple(r) for r in noms] == [(3, 1), (2, 3)]
    props = await db.fetchall("SELECT proposer_id, status FROM gif_proposals ORDER BY id")
    assert [tuple(r) for r in props] == [(1, "pending"), (2, "denied")]
    req = await db.fetchone("SELECT user_id, handled_by FROM gender_requests")
    assert (req["user_id"], req["handled_by"]) == (2, None)  # kept, handler cleared


async def test_purge_is_atomic(db):
    await _departed(db, 1)
    await db.execute(
        "INSERT INTO mod_reports (user_id, severity, reason, created_at) VALUES (1, 'low', 'x', ?)",
        (utcnow(),),
    )
    await db.execute(
        "CREATE TRIGGER boom BEFORE DELETE ON user_profile BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        await privacy.purge_departed(db, datetime.now(UTC) - timedelta(days=90))
    assert len(await db.fetchall("SELECT * FROM mod_reports")) == 1  # rolled back
    assert await profiles.get_profile(db, 1) is not None


async def test_purge_with_nobody_departed(db):
    await profiles.assume_defaults(db, 1)
    assert await privacy.purge_departed(db, datetime.now(UTC)) == 0
    assert await profiles.get_profile(db, 1) is not None


def test_private_roles_are_the_age_and_gender_roles():
    r = Config().roles
    assert privacy.private_roles(Config()) == {
        r.minor,
        r.male,
        r.female,
        r.unspecified,
        r.women_in_hockey,
    }


# --- wipe_user (/debug wipe-user) ----------------------------------------------

NOW = "2026-01-01T00:00:00+00:00"


async def seed_everything(db, uid: int) -> None:
    """A row naming `uid` in every table wipe_user covers (open items too), one
    per user column; `uid` keeps the rows apart (ids, urls, message ids)."""
    post = (
        "INSERT INTO link_check_posts (url, guild_id, channel_id, message_id, author_id, "
        "posted_at) VALUES (?, 1, 1, ?, ?, ?)"
    )
    pending = (
        "INSERT INTO link_checks_pending (url, created_at, next_try_at, charge_member) "
        "VALUES (?, ?, ?, ?)"
    )
    nomination = (
        "INSERT INTO nominations (team, nominee_id, nominator_id, closes_at, status) "
        "VALUES (?, ?, ?, ?, 'open')"
    )
    rows = [
        (
            "INSERT INTO user_profile (user_id, is_minor, gender, onboarded_at) "
            "VALUES (?, 0, 'female', ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO gender_requests (user_id, requested, created_at) VALUES (?, 'male', ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO mod_reports (user_id, severity, reason, created_at) "
            "VALUES (?, 'high', 'r', ?)",
            (uid, NOW),
        ),
        ("INSERT INTO stock_accounts (user_id, cash, created_at) VALUES (?, 100, ?)", (uid, NOW)),
        ("INSERT INTO stock_holdings (user_id, team, shares) VALUES (?, 'TOR', 1)", (uid,)),
        (
            "INSERT INTO stock_trades (user_id, team, shares, price, at) "
            "VALUES (?, 'TOR', 1, 10, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO parlays (user_id, stake, odds_milli, potential_payout, placed_at) "
            "VALUES (?, 10, 2000, 20, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO swear_counts (user_id, term, count, last_at) VALUES (?, 'x', 1, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO swear_messages (message_id, channel_id, user_id, term, count, at) "
            "VALUES (?, 1, ?, 'x', 1, ?)",
            (uid, uid, NOW),
        ),
        (
            "INSERT INTO fixed_links (message_id, original_id, channel_id, author_id, "
            "created_at) VALUES (?, 1, 1, ?, ?)",
            (uid, uid, NOW),
        ),
        ("INSERT INTO board_reactions (message_id, user_id, emoji) VALUES (1, ?, 'x')", (uid,)),
        # open: purge_departed would wait for these
        (nomination, ("TOR", uid, 1, NOW)),
        (nomination, ("MTL", uid + 1000, uid, NOW)),
        # their vote on someone else's poll (nominee uid + 2000)
        (nomination, ("BOS", uid + 2000, 1, NOW)),
        (
            "INSERT INTO nomination_votes (nomination_id, user_id, approve, voted_at) "
            "VALUES ((SELECT id FROM nominations WHERE nominee_id = ?), ?, 1, ?)",
            (uid + 2000, uid, NOW),
        ),
        (
            "INSERT INTO gif_proposals (team, event, url, proposer_id, status, created_at) "
            "VALUES ('TOR', 'goal', ?, ?, 'pending', ?)",
            (f"u{uid}", uid, NOW),
        ),
        ("INSERT INTO team_mods (team, user_id) VALUES ('TOR', ?)", (uid,)),
        (
            "INSERT INTO team_mutes (team, user_id, expires_at) VALUES ('TOR', ?, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO channel_mutes (channel_id, user_id, expires_at) VALUES (5, ?, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO exiled_users (user_id, added_by, added_at) VALUES (?, ?, ?)",
            (uid, uid, NOW),
        ),
        ("INSERT INTO quarantined_members (user_id, since) VALUES (?, ?)", (uid, NOW)),
        # a deferred link check only they posted, and one someone else posted too
        (pending, (f"only{uid}", NOW, NOW, uid)),
        (post, (f"only{uid}", uid, uid, NOW)),
        (pending, (f"shared{uid}", NOW, NOW, uid)),
        (post, (f"shared{uid}", uid, uid, NOW)),
        (post, (f"shared{uid}", uid + 1, 1, NOW)),
        # them as the moderator behind someone else's row
        (
            "INSERT INTO gender_requests (user_id, requested, status, created_at, handled_by) "
            "VALUES (?, 'male', 'approved', ?, ?)",
            (uid + 3000, NOW, uid),
        ),
        (
            "INSERT INTO link_bans (url, host, source, banned_by, banned_at) "
            "VALUES (?, 'h', 'moderator', ?, ?)",
            (f"ban{uid}", uid, NOW),
        ),
        (
            "INSERT INTO link_allows (url, host, allowed_by, allowed_at) VALUES (?, 'h', ?, ?)",
            (f"ok{uid}", uid, NOW),
        ),
    ]
    for sql, params in rows:
        await db.execute(sql, params)


async def rows_naming(db, uid: int) -> dict[str, int]:
    """{table: rows} where a WIPED_ROWS or ATTRIBUTION_COLUMNS column is `uid`."""
    found: dict[str, int] = {}
    for table, column in (*privacy.WIPED_ROWS, *privacy.ATTRIBUTION_COLUMNS):
        count = f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?"  # module constants
        row = await db.fetchone(count, (uid,))
        if row is not None and row["n"]:
            found[table] = found.get(table, 0) + row["n"]
    return found


async def test_wipe_user_clears_every_table_and_spares_others(db):
    await seed_everything(db, 42)
    await seed_everything(db, 7)
    before_7 = await rows_naming(db, 7)
    changed = await privacy.wipe_user(db, 42)
    # all but the open nomination they made (someone else's election)
    assert await rows_naming(db, 42) == {"nominations": 1}
    assert await rows_naming(db, 7) == before_7  # another user's rows untouched
    assert changed["nominations"] == 1 and changed["link_checks_pending"] == 2  # 1 deleted
    assert set(changed) == {t for t, _ in (*privacy.WIPED_ROWS, *privacy.ATTRIBUTION_COLUMNS)}
    # someone else's rows they only handled are kept, unattributed
    kept = await db.fetchone("SELECT handled_by FROM gender_requests WHERE user_id = 3042")
    assert kept is not None and kept["handled_by"] is None
    pending = {r["url"] for r in await db.fetchall("SELECT url FROM link_checks_pending")}
    assert "shared42" in pending and "only42" not in pending
    assert await privacy.wipe_user(db, 42) == {}


async def test_wipe_user_keeps_an_open_nomination_they_only_made(db):
    await _nomination(db, 5, 42, "open")  # someone else's election: kept, votes too
    await _nomination(db, 6, 42, "passed")  # closed: deleted
    await db.execute(
        "INSERT INTO nomination_votes (nomination_id, user_id, approve, voted_at) "
        "VALUES ((SELECT id FROM nominations WHERE nominee_id = 5), 8, 1, ?)",
        (NOW,),
    )
    assert await privacy.wipe_user(db, 42) == {"nominations": 1}
    noms = await db.fetchall("SELECT nominee_id, status FROM nominations")
    assert [(r["nominee_id"], r["status"]) for r in noms] == [(5, "open")]
    votes = await db.fetchall("SELECT user_id FROM nomination_votes")
    assert [r["user_id"] for r in votes] == [8]


# columns naming a user without the _id/_by suffix rules below
USER_COLUMNS = {"user_id", "author_id", "nominee_id", "nominator_id", "proposer_id"}
USER_COLUMNS |= {"charge_member"}


async def test_wipe_user_covers_every_user_column_in_the_schema(db):
    """A migration adding a user column must add it to WIPED_ROWS or
    ATTRIBUTION_COLUMNS too."""
    covered = {*privacy.WIPED_ROWS, *privacy.ATTRIBUTION_COLUMNS}
    tables = await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    missing = []
    for t in tables:
        for col in await db.fetchall(f"PRAGMA table_info({t['name']})"):
            name = col["name"]
            user_column = name in USER_COLUMNS or name.endswith("_by")
            if user_column and (t["name"], name) not in covered:
                missing.append(f"{t['name']}.{name}")
    assert missing == []
