from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from vezina import privacy
from vezina.cogs.privacy import Privacy
from vezina.config import Config
from vezina.db import utcnow
from vezina.onboarding import store as profiles


async def test_departed_members_are_purged_after_the_retention(db):
    await profiles.set_minor(db, 1, True)  # left long ago
    await profiles.set_minor(db, 2, False)  # left recently
    await profiles.set_minor(db, 3, False)  # still here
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

    assert await privacy.purge_departed(db, datetime.now(UTC) - timedelta(days=90)) == 1
    assert await profiles.get_profile(db, 1) is None
    assert await db.fetchall("SELECT * FROM mod_reports") == []
    assert await db.fetchall("SELECT * FROM gender_requests") == []
    assert await profiles.get_profile(db, 2) is not None
    assert await profiles.get_profile(db, 3) is not None


async def test_rejoining_cancels_the_purge(db):
    cog = Privacy(SimpleNamespace(db=db, config=Config()))
    await profiles.set_minor(db, 1, True)
    member = SimpleNamespace(id=1, bot=False)
    await cog.on_member_remove(member)
    assert (await db.fetchone("SELECT left_at FROM user_profile"))["left_at"]
    await cog.on_member_join(member)
    assert (await db.fetchone("SELECT left_at FROM user_profile"))["left_at"] is None
    await cog.purge_loop.coro(cog)
    assert (await profiles.get_profile(db, 1)).is_minor is True  # kept: still a member
