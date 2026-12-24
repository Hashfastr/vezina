from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina import names
from vezina.config import Config, RolesConfig
from vezina.layout.spec import build_spec
from vezina.services.archive import (
    ArchiveIt,
    DeleteVoice,
    Relocate,
    adopt_untracked_games,
    archive_channel,
    archive_overwrites,
    channel_kind,
    decide,
    prune_archive,
    select_for_pruning,
)

NOW = datetime(2026, 11, 22, tzinfo=UTC)
CFG = Config()
SPEC = build_spec(CFG)


class Obj:
    """Hashable attribute bag (usable as an overwrite key)."""

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


def make_category(name) -> Any:
    return Obj(name=name, channels=[])


def make_channel(name, category=None, kind=discord.ChannelType.text, channel_id=1) -> Any:
    voice = kind in (discord.ChannelType.voice, discord.ChannelType.stage_voice)
    ch = MagicMock(spec=discord.VoiceChannel if voice else discord.TextChannel)
    ch.name, ch.id, ch.type, ch.category = name, channel_id, kind, category
    ch.overwrites = {}
    ch.last_message_id = None
    ch.edit = AsyncMock()
    ch.delete = AsyncMock()
    return ch


def make_role(name, role_id=0) -> Any:
    role = MagicMock(spec=discord.Role)
    role.name, role.id = name, role_id
    return role


ADMINISTRATOR = discord.Permissions.all()


def make_guild(categories=(), roles=(), channels=(), bot_permissions=ADMINISTRATOR) -> Any:
    guild: Any = Obj(categories=list(categories), roles=list(roles))
    guild.default_role = Obj(name="@everyone")
    guild.me = Obj(name="vezina", guild_permissions=bot_permissions)
    guild.self_role = None
    by_id = {c.id: c for c in channels}
    guild.get_channel = by_id.get
    guild.get_role = {r.id: r for r in roles if getattr(r, "id", 0)}.get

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
        # parked channels never go home: Legacy holds the old server's, Archive the removed
        ("text", "Hockey", names.LEGACY, ArchiveIt()),
        ("text", "Hockey", "Legacy 2", ArchiveIt()),
        ("text", "Hockey", names.ARCHIVE, ArchiveIt()),
    ],
)
def test_decide(kind, home, current, expected):
    assert decide(kind, home, current) == expected


def test_decide_archives_when_home_already_has_the_name():
    assert decide("text", "Hockey", "Games", home_taken=True) == ArchiveIt()


def test_channel_kind():
    assert channel_kind(make_channel("v", kind=discord.ChannelType.voice)) == "voice"
    assert channel_kind(make_channel("s", kind=discord.ChannelType.stage_voice)) == "voice"
    assert channel_kind(make_channel("t")) == "text"


def test_archive_overwrites_without_moderator():
    guild = make_guild()
    ow = archive_overwrites(guild, [])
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

    decision = await archive_channel(guild, ch, db, config=CFG, reason="r")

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
    await archive_channel(guild, ch, db, config=CFG, reason="r")
    guild.create_category.assert_not_awaited()
    assert ch.edit.await_args.kwargs["category"] is archive


async def test_archive_deletes_voice(db):
    guild = make_guild()
    ch = make_channel("edm-at-car", kind=discord.ChannelType.voice)
    decision = await archive_channel(guild, ch, db, config=CFG, reason="r")
    assert decision == DeleteVoice()
    ch.delete.assert_awaited_once()
    ch.edit.assert_not_awaited()
    assert await db.fetchall("SELECT * FROM archived_channels") == []


async def test_relocate_moves_without_archiving(db):
    hockey, games = make_category(names.HOCKEY), make_category("Games")
    guild = make_guild(categories=[hockey, games])
    ch = make_channel(names.GENERAL, category=games)
    ch.overwrites = {}
    decision = await archive_channel(guild, ch, db, config=CFG, spec=SPEC, reason="r")
    assert decision == Relocate(names.HOCKEY)
    ch.edit.assert_awaited_once()
    kwargs = ch.edit.await_args.kwargs
    assert kwargs["category"] is hockey and "sync_permissions" not in kwargs
    guild.create_category.assert_not_awaited()
    assert await db.fetchall("SELECT * FROM archived_channels") == []


async def test_relocate_applies_channel_spec_overwrites_not_category(db):
    """#freaky-memes keeps its minor deny (the Hockey category has none); member
    overwrites survive, stale role overwrites don't."""
    mod, minor, unverified = make_role("Moderator"), make_role("Minor"), make_role("Unverified")
    stale = make_role("Edmonton Oilers")
    hockey, games = make_category(names.HOCKEY), make_category("Games")
    guild = make_guild(categories=[hockey, games], roles=[mod, minor, unverified, stale])
    ch = make_channel(names.FREAKY_MEMES, category=games)
    member = Obj(name="team-mod")
    ch.overwrites = {
        member: discord.PermissionOverwrite(manage_messages=True),
        stale: discord.PermissionOverwrite(view_channel=True),
    }
    cfg = Config(roles=RolesConfig(minor="Minor"))

    await archive_channel(guild, ch, db, config=cfg, spec=build_spec(cfg), reason="r")

    ow = ch.edit.await_args.kwargs["overwrites"]
    assert set(ow) == {member, mod, minor, unverified}
    assert ow[minor].view_channel is False
    assert ow[mod].view_channel is True
    assert ow[member].manage_messages is True


async def test_relocate_read_only_channel_stays_read_only(db):
    mod = make_role("Moderator")
    info, games = make_category(names.INFORMATION), make_category("Games")
    guild = make_guild(categories=[info, games], roles=[mod])
    guild.self_role = make_role("Vezina")
    ch = make_channel(names.RULES, category=games)
    ch.overwrites = {}

    await archive_channel(guild, ch, db, config=CFG, spec=SPEC, reason="r")

    ow = ch.edit.await_args.kwargs["overwrites"]
    assert ow[guild.default_role].send_messages is False
    assert ow[mod].send_messages is True
    assert ow[guild.self_role].send_messages is True  # the bot isn't locked out


async def test_relocate_leaves_out_overwrite_flags_the_bot_lacks(db):
    """A bot without Use External Apps (or thread creation) server-wide can't set
    them in an overwrite: Discord would refuse the whole move (403), so they're
    left out as /setup leaves them out, and the rest of the spec is applied."""
    from vezina.bot import BOT_PERMISSIONS

    mod = make_role("Moderator")
    info, games = make_category(names.INFORMATION), make_category("Games")
    perms = discord.Permissions(BOT_PERMISSIONS.value)
    perms.update(use_external_apps=False)
    guild = make_guild(categories=[info, games], roles=[mod], bot_permissions=perms)
    ch = make_channel(names.RULES, category=games)

    await archive_channel(guild, ch, db, config=CFG, spec=SPEC, reason="r")

    ow = ch.edit.await_args.kwargs["overwrites"]
    everyone = ow[guild.default_role]
    assert everyone.send_messages is False and everyone.view_channel is None
    assert everyone.use_external_apps is None
    assert everyone.create_public_threads is None  # not in BOT_PERMISSIONS either
    assert ow[mod].send_messages is True


@pytest.mark.parametrize("parked", [names.LEGACY, names.ARCHIVE])
async def test_archiving_a_parked_spec_channel_keeps_it_archived(db, parked):
    """Old #memes in Legacy (or an archived #memes) must not be published in
    Hockey next to the live #memes /setup created."""
    hockey, old = make_category(names.HOCKEY), make_category(parked)
    hockey.channels = [make_channel(names.MEMES, category=hockey, channel_id=2)]
    guild = make_guild(categories=[hockey, old])
    ch = make_channel(names.MEMES, category=old, channel_id=1)

    decision = await archive_channel(guild, ch, db, config=CFG, spec=SPEC, reason="r")

    assert decision == ArchiveIt()
    kwargs = ch.edit.await_args.kwargs
    assert kwargs["category"].name == names.ARCHIVE
    assert kwargs["overwrites"][guild.default_role].view_channel is False


async def test_archive_when_home_already_has_a_live_copy(db):
    hockey, games = make_category(names.HOCKEY), make_category("Games")
    hockey.channels = [make_channel(names.GENERAL, category=hockey, channel_id=2)]
    guild = make_guild(categories=[hockey, games])
    ch = make_channel(names.GENERAL, category=games, channel_id=1)
    decision = await archive_channel(guild, ch, db, config=CFG, spec=SPEC, reason="r")
    assert decision == ArchiveIt()
    assert ch.edit.await_args.kwargs["category"].name == names.ARCHIVE


async def test_relocate_falls_back_to_archive_when_home_missing(db):
    guild = make_guild()
    ch = make_channel(names.GENERAL)
    decision = await archive_channel(guild, ch, db, config=CFG, spec=SPEC, reason="r")
    assert decision == ArchiveIt()


async def test_archive_uses_moderator_role_by_id(db):
    """moderator_id wins over a same-named lookalike, whatever the real role is called."""
    staff, lookalike = make_role("Staff", 77), make_role("Moderator", 78)
    guild = make_guild(roles=[lookalike, staff])
    ch = make_channel("old-chat", category=make_category("Games"))
    cfg = Config(roles=RolesConfig(moderator_id=77))

    await archive_channel(guild, ch, db, config=cfg, reason="r")

    ow = ch.edit.await_args.kwargs["overwrites"]
    assert staff in ow and lookalike not in ow
    assert guild.categories[-1].overwrites[staff].view_channel is True


TWO_MODS = Config(roles=RolesConfig(moderator_id=77, moderator_ids=(88,)))


async def test_archive_gives_every_moderator_role_access(db):
    """A second moderator role (`[roles] moderator_ids`) sees the Archive
    category and the archived channel, like the first."""
    main, senior = make_role("Staff", 77), make_role("Senior Mods", 88)
    guild = make_guild(roles=[main, senior])
    ch = make_channel("old-chat", category=make_category("Games"))

    await archive_channel(guild, ch, db, config=TWO_MODS, reason="r")

    ow = ch.edit.await_args.kwargs["overwrites"]
    assert ow[main].view_channel is True and ow[senior].view_channel is True
    archive = guild.categories[-1].overwrites
    assert archive[main].view_channel is True and archive[senior].view_channel is True


async def test_relocate_gives_every_moderator_role_the_spec_overwrites(db):
    main, senior = make_role("Staff", 77), make_role("Senior Mods", 88)
    info, games = make_category(names.INFORMATION), make_category("Games")
    guild = make_guild(categories=[info, games], roles=[main, senior])
    ch = make_channel(names.RULES, category=games)

    await archive_channel(guild, ch, db, config=TWO_MODS, spec=build_spec(TWO_MODS), reason="r")

    ow = ch.edit.await_args.kwargs["overwrites"]
    for role in (main, senior):
        assert ow[role].view_channel is True and ow[role].send_messages is True


async def test_archive_makes_room_when_category_full(db):
    archive = make_category(names.ARCHIVE)
    old = make_channel("old", category=archive, channel_id=7)
    archive.channels = [old, *(Obj(id=100 + i, name="x") for i in range(1, 50))]
    guild = make_guild(categories=[archive], channels=[old])
    await insert_row(db, 7, 60)  # the oldest is evicted
    for i in range(1, 50):
        await insert_row(db, 100 + i, 60 - i)
    await archive_channel(guild, make_channel("new"), db, config=CFG, reason="r")
    old.delete.assert_awaited_once()
    assert len(await db.fetchall("SELECT * FROM archived_channels")) == 50  # 49 kept + new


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


async def test_rearchiving_keeps_original_archived_at(db):
    archive = make_category(names.ARCHIVE)
    guild = make_guild(categories=[archive])
    ch = make_channel("old-chat", category=archive, channel_id=42)
    await insert_row(db, 42, 80)
    sql = "SELECT archived_at, reason FROM archived_channels WHERE channel_id = 42"
    before = (await db.fetchone(sql))["archived_at"]
    await archive_channel(guild, ch, db, config=CFG, reason="again")
    row = await db.fetchone(sql)
    assert row["archived_at"] == before and row["reason"] == "again"


async def test_rearchiving_in_a_full_archive_evicts_nothing(db):
    archive = make_category(names.ARCHIVE)
    old = make_channel("old", category=archive, channel_id=7)
    ch = make_channel("again", category=archive, channel_id=8)
    archive.channels = [Obj()] * 50
    guild = make_guild(categories=[archive], channels=[old, ch])
    await insert_row(db, 7, 60)
    await insert_row(db, 8, 1)
    await archive_channel(guild, ch, db, config=CFG, reason="r")
    old.delete.assert_not_awaited()


async def test_archiving_a_restored_channel_restamps_it(db):
    games = make_category("Games")
    guild = make_guild(categories=[games, make_category(names.ARCHIVE)])
    ch = make_channel("old-chat", category=games, channel_id=42)
    await insert_row(db, 42, 80)  # stale row of a channel a moderator moved back out
    await archive_channel(guild, ch, db, config=CFG, reason="r")
    row = await db.fetchone("SELECT archived_at FROM archived_channels WHERE channel_id = 42")
    assert datetime.fromisoformat(row["archived_at"]) > datetime.now(UTC) - timedelta(minutes=1)


async def test_full_archive_of_untracked_game_channels_makes_room(db):
    """vezina-563: Archive full of game channels with no archive rows (database
    reset): they're adopted by creation time and the oldest is pruned. A
    non-game channel a moderator parked there is never adopted."""
    archive = make_category(names.ARCHIVE)
    base = discord.utils.time_snowflake(NOW - timedelta(days=100))
    # created a second apart, oldest first
    games = [
        make_channel("abc-at-xyz", archive, channel_id=base + (i << 22) * 1000) for i in range(49)
    ]
    keepsake = make_channel("old-general", archive, channel_id=base - 1)
    archive.channels = [keepsake, *games]
    guild = make_guild(categories=[archive], channels=[keepsake, *games])

    await archive_channel(
        guild, make_channel("new-at-one", channel_id=5), db, config=CFG, reason="r"
    )

    games[0].delete.assert_awaited_once()  # the oldest game channel
    assert not any(g.delete.await_count for g in games[1:])
    keepsake.delete.assert_not_awaited()
    rows = await db.fetchall("SELECT channel_id FROM archived_channels")
    assert keepsake.id not in {r["channel_id"] for r in rows}


async def test_untracked_game_channel_is_dated_by_its_last_message(db):
    """An adopted game channel's archive date is its last message's, not its
    creation's: one archived lately isn't pruned as if it were old."""
    archive = make_category(names.ARCHIVE)
    created = discord.utils.time_snowflake(NOW - timedelta(days=30))
    last = discord.utils.time_snowflake(NOW - timedelta(days=2))
    talked = make_channel("abc-at-xyz", archive, channel_id=created)
    talked.last_message_id = last
    quiet = make_channel("def-at-xyz", archive, channel_id=created + 1)
    archive.channels = [talked, quiet]

    assert await adopt_untracked_games(archive, db) == 2

    rows = await db.fetchall("SELECT channel_id, archived_at FROM archived_channels")
    dates = {r["channel_id"]: r["archived_at"] for r in rows}
    assert dates[talked.id] == discord.utils.snowflake_time(last).isoformat()
    assert dates[quiet.id] == discord.utils.snowflake_time(quiet.id).isoformat()
