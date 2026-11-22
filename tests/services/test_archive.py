from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import discord
import pytest

from vezina import names
from vezina.services.archive import (
    ArchiveIt,
    DeleteVoice,
    Relocate,
    archive_channel,
    archive_overwrites,
    channel_kind,
    decide,
    prune_archive,
    select_for_pruning,
)

NOW = datetime(2026, 11, 22, tzinfo=UTC)


class Obj:
    """Hashable attribute bag (usable as an overwrite key)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def make_category(name):
    return Obj(name=name, channels=[])


def make_channel(name, category=None, kind=discord.ChannelType.text, channel_id=1):
    ch = Obj(name=name, id=channel_id, type=kind, category=category)
    ch.edit = AsyncMock()
    ch.delete = AsyncMock()
    return ch


def make_guild(categories=(), roles=(), channels=()):
    guild = Obj(categories=list(categories), roles=list(roles))
    guild.default_role = Obj(name="@everyone")
    guild.me = Obj(name="vezina")
    by_id = {c.id: c for c in channels}
    guild.get_channel = by_id.get

    async def create_category(name, overwrites, reason):
        cat = make_category(name)
        cat.overwrites = overwrites
        guild.categories.append(cat)
        return cat

    guild.create_category = AsyncMock(side_effect=create_category)
    return guild


@pytest.mark.parametrize(
    ("kind", "home", "current", "expected"),
    [
        ("voice", "Games", None, DeleteVoice()),
        ("voice", None, None, DeleteVoice()),
        ("text", "Hockey", "Games", Relocate("Hockey")),
        ("text", "Hockey", None, Relocate("Hockey")),
        ("text", "Hockey", "Hockey", ArchiveIt()),
        ("text", None, "Games", ArchiveIt()),
        ("text", None, None, ArchiveIt()),
    ],
)
def test_decide(kind, home, current, expected):
    assert decide("x", kind, home, current) == expected


def test_channel_kind():
    assert channel_kind(make_channel("v", kind=discord.ChannelType.voice)) == "voice"
    assert channel_kind(make_channel("s", kind=discord.ChannelType.stage_voice)) == "voice"
    assert channel_kind(make_channel("t")) == "text"


def test_archive_overwrites_without_moderator():
    guild = make_guild()
    ow = archive_overwrites(guild, None)
    assert ow[guild.default_role].view_channel is False
    assert ow[guild.me].view_channel is True
    assert len(ow) == 2


def rows(*ages_days):
    return [
        {"channel_id": i, "archived_at": (NOW - timedelta(days=d)).isoformat()}
        for i, d in enumerate(ages_days)
    ]


def test_select_for_pruning_by_age():
    assert select_for_pruning(rows(1, 20, 13, 15), retain_days=14, cap=50, now=NOW) == [3, 1]


def test_select_for_pruning_by_cap_keeps_newest():
    assert select_for_pruning(rows(3, 1, 2, 4), retain_days=14, cap=2, now=NOW) == [0, 3]


def test_select_for_pruning_no_age_rule():
    assert select_for_pruning(rows(100, 1), retain_days=None, cap=50, now=NOW) == []


async def test_archive_creates_category_and_records(db):
    mod = Obj(name="Moderator")
    games = make_category("Games")
    guild = make_guild(categories=[games], roles=[mod])
    ch = make_channel("old-chat", category=games, channel_id=42)

    decision = await archive_channel(guild, ch, db, moderator_role_name="Moderator", reason="r")

    assert decision == ArchiveIt()
    guild.create_category.assert_awaited_once()
    archive = guild.categories[-1]
    assert archive.name == names.ARCHIVE
    assert archive.overwrites[guild.default_role].view_channel is False
    assert archive.overwrites[mod].view_channel is True
    kwargs = ch.edit.await_args.kwargs
    assert kwargs["category"] is archive
    assert set(kwargs["overwrites"]) == {guild.default_role, guild.me, mod}
    assert kwargs["overwrites"][guild.default_role].view_channel is False
    assert kwargs["overwrites"][mod].view_channel is True
    row = await db.fetchone("SELECT * FROM archived_channels WHERE channel_id = 42")
    assert row["name"] == "old-chat" and row["reason"] == "r"


async def test_archive_reuses_existing_category(db):
    archive = make_category(names.ARCHIVE)
    guild = make_guild(categories=[archive])
    ch = make_channel("x")
    await archive_channel(guild, ch, db, moderator_role_name="Moderator", reason="r")
    guild.create_category.assert_not_awaited()
    assert ch.edit.await_args.kwargs["category"] is archive


async def test_archive_deletes_voice(db):
    guild = make_guild()
    ch = make_channel("edm-at-car", kind=discord.ChannelType.voice)
    decision = await archive_channel(guild, ch, db, moderator_role_name="M", reason="r")
    assert decision == DeleteVoice()
    ch.delete.assert_awaited_once()
    ch.edit.assert_not_awaited()
    assert await db.fetchall("SELECT * FROM archived_channels") == []


async def test_relocate_moves_without_archiving(db):
    hockey, games = make_category("Hockey"), make_category("Games")
    guild = make_guild(categories=[hockey, games])
    ch = make_channel("trade-talk", category=games)
    decision = await archive_channel(
        guild, ch, db, moderator_role_name="M", home_category=lambda name: "Hockey", reason="r"
    )
    assert decision == Relocate("Hockey")
    ch.edit.assert_awaited_once_with(category=hockey, sync_permissions=True, reason="r")
    guild.create_category.assert_not_awaited()
    assert await db.fetchall("SELECT * FROM archived_channels") == []


async def test_relocate_falls_back_to_archive_when_home_missing(db):
    guild = make_guild()
    ch = make_channel("x")
    decision = await archive_channel(
        guild, ch, db, moderator_role_name="M", home_category="Gone", reason="r"
    )
    assert decision == ArchiveIt()


async def test_archive_makes_room_when_category_full(db):
    archive = make_category(names.ARCHIVE)
    old = make_channel("old", category=archive, channel_id=7)
    archive.channels = [Obj()] * 50
    guild = make_guild(categories=[archive], channels=[old])
    await insert_row(db, 7, 60)  # the oldest is evicted
    for i in range(1, 50):
        await insert_row(db, 100 + i, 60 - i)
    await archive_channel(guild, make_channel("new"), db, moderator_role_name="M", reason="r")
    old.delete.assert_awaited_once()


async def insert_row(db, channel_id, days_ago):
    stamp = (NOW - timedelta(days=days_ago)).isoformat()
    await db.execute("INSERT INTO archived_channels VALUES (?, 'n', 'r', ?)", (channel_id, stamp))


async def test_prune_deletes_channel_and_row(db):
    archive = make_category(names.ARCHIVE)
    old, fresh = (
        make_channel("old", archive, channel_id=1),
        make_channel("new", archive, channel_id=2),
    )
    guild = make_guild(channels=[old, fresh])
    await insert_row(db, 1, 30)
    await insert_row(db, 2, 1)

    assert await prune_archive(guild, db, retain_days=14, now=NOW) == [1]

    old.delete.assert_awaited_once()
    fresh.delete.assert_not_awaited()
    remaining = await db.fetchall("SELECT channel_id FROM archived_channels")
    assert [r["channel_id"] for r in remaining] == [2]


async def test_prune_spares_restored_channel_and_handles_missing(db):
    restored = make_channel("back", make_category("Hockey"), channel_id=1)
    restored.delete.side_effect = AssertionError("must not delete")
    guild = make_guild(channels=[restored])
    await insert_row(db, 1, 30)
    await insert_row(db, 2, 30)  # channel already gone
    assert sorted(await prune_archive(guild, db, retain_days=14, now=NOW)) == [1, 2]
    assert await db.fetchall("SELECT * FROM archived_channels") == []


async def test_prune_keeps_row_when_delete_is_forbidden(db):
    from unittest.mock import MagicMock

    import discord

    archive = make_category(names.ARCHIVE)
    stuck, other = (
        make_channel("stuck", archive, channel_id=1),
        make_channel("other", archive, channel_id=2),
    )
    stuck.delete.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    guild = make_guild(channels=[stuck, other])
    await insert_row(db, 1, 30)
    await insert_row(db, 2, 30)
    await prune_archive(guild, db, retain_days=14, now=NOW)
    other.delete.assert_awaited_once()  # the failure didn't stop the rest
    remaining = await db.fetchall("SELECT channel_id FROM archived_channels")
    assert [r["channel_id"] for r in remaining] == [1]
