from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from vezina import privacy
from vezina.cogs.privacy import Privacy
from vezina.config import BotConfig, Config
from vezina.onboarding import store as profiles


def test_departure_changes():
    rows = [(1, None), (2, "2026-01-01"), (3, None), (4, "2026-01-01")]
    assert privacy.departure_changes(iter(rows), [3, 4]) == ([1], [4])


async def left_at(db, uid):
    return (await db.fetchone("SELECT left_at FROM user_profile WHERE user_id = ?", (uid,)))[
        "left_at"
    ]


def bot_with(db, members, chunked=True, guild_id=0) -> Any:  # duck-typed Vezina
    guild = SimpleNamespace(
        id=1234, chunked=chunked, members=[SimpleNamespace(id=m) for m in members]
    )
    return SimpleNamespace(
        db=db,
        config=Config(bot=BotConfig(guild_id=guild_id)),
        guilds=[guild],
        get_guild=lambda gid: guild if gid == guild.id else None,
    )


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


async def test_on_ready_uses_the_configured_guild(db):
    """guild_id 0 (the default, tested above) means the first guild joined; a
    configured id picks that guild, and one the bot isn't in syncs nothing."""
    await profiles.ensure_profile(db, 1)
    await Privacy(bot_with(db, members=[], guild_id=999)).on_ready()
    assert await left_at(db, 1) is None
    await Privacy(bot_with(db, members=[], guild_id=1234)).on_ready()
    assert await left_at(db, 1) is not None


async def test_incomplete_member_list_marks_nobody(db):
    await profiles.ensure_profile(db, 1)
    await Privacy(bot_with(db, members=[], chunked=False)).on_ready()
    assert await left_at(db, 1) is None


async def test_purge_spares_a_member_who_rejoined_while_offline(db):
    await profiles.claim_minor(db, 1, True)
    old = (datetime.now(UTC) - timedelta(days=100)).isoformat()
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 1", (old,))
    cog = Privacy(bot_with(db, members=[1]))
    await cog.purge_loop.coro(cog)
    profile = await profiles.get_profile(db, 1)
    assert profile is not None and profile.is_minor is True


async def test_no_purge_while_the_member_list_is_incomplete(db, caplog):
    """vezina-9nf.40: the departure catch-up is skipped until the member list
    is complete, and the purge with it: a member who rejoined while the bot
    was offline still carries the old left_at and would lose their profile."""
    import logging

    await profiles.claim_minor(db, 1, True)
    old = (datetime.now(UTC) - timedelta(days=100)).isoformat()
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 1", (old,))
    cog = Privacy(bot_with(db, members=[1], chunked=False))
    with caplog.at_level(logging.INFO):
        await cog.purge_loop.coro(cog)
    profile = await profiles.get_profile(db, 1)
    assert profile is not None and profile.is_minor is True
    assert "privacy purge skipped" in caplog.text
