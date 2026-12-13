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
    await profiles.claim_minor(db, 1, True)  # left long ago
    await profiles.claim_minor(db, 2, False)  # left recently
    await profiles.claim_minor(db, 3, False)  # still here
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
    await profiles.claim_minor(db, 1, True)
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
    await profiles.claim_minor(db, user_id, False)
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
    await profiles.claim_minor(db, 2, False)  # still here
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
    await profiles.claim_minor(db, 1, False)
    assert await privacy.purge_departed(db, datetime.now(UTC)) == 0
    assert await profiles.get_profile(db, 1) is not None
