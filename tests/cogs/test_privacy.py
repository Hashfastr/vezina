from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from vezina import privacy
from vezina.cogs.privacy import Privacy
from vezina.config import Config
from vezina.onboarding import store as profiles


def test_departure_changes():
    rows = [(1, None), (2, "2026-01-01"), (3, None), (4, "2026-01-01")]
    assert privacy.departure_changes(iter(rows), [3, 4]) == ([1], [4])


async def left_at(db, uid):
    return (await db.fetchone("SELECT left_at FROM user_profile WHERE user_id = ?", (uid,)))[
        "left_at"
    ]


def bot_with(db, members, chunked=True) -> Any:  # duck-typed Vezina
    guild = SimpleNamespace(chunked=chunked, members=[SimpleNamespace(id=m) for m in members])
    return SimpleNamespace(db=db, config=Config(), get_guild=lambda gid: guild)


async def test_on_ready_catches_up_on_leaves_and_rejoins(db):
    for uid in (1, 2, 3):
        await profiles.ensure_profile(db, uid)
    await privacy.mark_left(db, 2)  # left, rejoined while offline
    await privacy.mark_left(db, 3)  # left, still gone: keeps the original date
    original = await left_at(db, 3)
    await Privacy(bot_with(db, members=[2])).on_ready()
    assert await left_at(db, 1) is not None  # left while offline
    assert await left_at(db, 2) is None
    assert await left_at(db, 3) == original


async def test_incomplete_member_list_marks_nobody(db):
    await profiles.ensure_profile(db, 1)
    await Privacy(bot_with(db, members=[], chunked=False)).on_ready()
    assert await left_at(db, 1) is None


async def test_purge_spares_a_member_who_rejoined_while_offline(db):
    await profiles.set_minor(db, 1, True)
    old = (datetime.now(UTC) - timedelta(days=100)).isoformat()
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 1", (old,))
    cog = Privacy(bot_with(db, members=[1]))
    await cog.purge_loop.coro(cog)
    profile = await profiles.get_profile(db, 1)
    assert profile is not None and profile.is_minor is True
