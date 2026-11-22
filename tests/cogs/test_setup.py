from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from vezina.cogs import setup as setup_cog
from vezina.config import Config
from vezina.layout.reconcile import (
    CreateCategory,
    CreateChannel,
    CreateRole,
    MoveChannel,
    SyncOverwrites,
)
from vezina.layout.spec import EVERYONE, build_spec


def fake_role(name):
    role = MagicMock(spec=discord.Role)
    role.name = name
    return role


def fake_category(name):
    cat = MagicMock(spec=discord.CategoryChannel)
    cat.name = name
    cat.overwrites = {}
    cat.edit = AsyncMock()
    return cat


def fake_channel(name, category, cls=discord.TextChannel):
    ch = MagicMock(spec=cls)
    ch.name = name
    ch.category = category
    ch.overwrites = {}
    ch.edit = AsyncMock()
    return ch


def fake_guild(roles=(), categories=(), channels=()):
    guild = MagicMock(spec=discord.Guild)
    guild.default_role = fake_role(EVERYONE)
    guild.self_role = None
    guild.roles = [guild.default_role, *roles]
    guild.categories = list(categories)
    guild.channels = [*categories, *channels]
    guild.create_role = AsyncMock(side_effect=lambda name, **kw: fake_role(name))
    guild.create_category = AsyncMock(side_effect=lambda name, **kw: fake_category(name))
    guild.create_text_channel = AsyncMock(
        side_effect=lambda name, category, **kw: fake_channel(name, category)
    )
    guild.create_voice_channel = AsyncMock(
        side_effect=lambda name, category, **kw: fake_channel(name, category, discord.VoiceChannel)
    )
    return guild


def test_snapshot_guild():
    games, voice = fake_category("Games"), fake_category("Voice")
    guild = fake_guild(
        roles=[fake_role("Moderator")],
        categories=[games, voice],
        channels=[
            fake_channel("standings", games),
            fake_channel("vc-chat-1", voice, discord.VoiceChannel),
            fake_channel("loose", None),
        ],
    )
    snap = setup_cog.snapshot_guild(guild)
    assert snap.roles == {EVERYONE, "Moderator"}
    assert snap.categories == {"Games": {"standings": "text"}, "Voice": {"vc-chat-1": "voice"}}
    assert snap.locations == {"standings": "Games", "vc-chat-1": "Voice", "loose": None}


def test_to_permission_overwrites_maps_roles_and_skips_unknown():
    everyone, mod = fake_role(EVERYONE), fake_role("Moderator")
    mapping = {
        EVERYONE: (frozenset(), frozenset({"view_channel"})),
        "Moderator": (frozenset({"view_channel", "send_messages"}), frozenset()),
        "Ghost": (frozenset({"view_channel"}), frozenset()),
    }
    result = setup_cog.to_permission_overwrites(mapping, {EVERYONE: everyone, "Moderator": mod})
    assert result == {
        everyone: discord.PermissionOverwrite(view_channel=False),
        mod: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }


async def test_apply_creates_in_order_and_tracks_new_objects():
    guild = fake_guild()
    ow = {"News Feed": (frozenset({"view_channel"}), frozenset())}
    actions = [
        CreateRole("News Feed", color=0x123456),
        CreateCategory("News", ow),
        CreateChannel("news-feed", "text", "News", "topic", ow),
        CreateChannel("vc", "voice", "News", "", {}),
    ]
    counts = await setup_cog.apply_actions(guild, actions)
    assert counts == {"CreateRole": 1, "CreateCategory": 1, "CreateChannel": 2}
    guild.create_role.assert_awaited_once()
    assert guild.create_role.await_args.kwargs["colour"] == discord.Colour(0x123456)
    assert guild.create_category.await_args.args == ("News",)
    text_kwargs = guild.create_text_channel.await_args.kwargs
    assert text_kwargs["category"].name == "News"
    assert text_kwargs["topic"] == "topic"
    (role,) = text_kwargs["overwrites"]
    assert role.name == "News Feed"
    guild.create_voice_channel.assert_awaited_once()


async def test_apply_move_and_sync_skips_unchanged():
    info, hockey = fake_category("Information"), fake_category("Hockey")
    rules = fake_channel("rules", hockey)
    guild = fake_guild(categories=[info, hockey], channels=[rules])
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    hockey.overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
    counts = await setup_cog.apply_actions(
        guild,
        [
            MoveChannel("rules", "Information"),
            SyncOverwrites("Hockey", True, deny_all),
            SyncOverwrites("rules", False, deny_all),
        ],
    )
    rules.edit.assert_any_await(category=info, reason=setup_cog.REASON)
    hockey.edit.assert_not_awaited()
    assert counts == {"MoveChannel": 1, "SyncOverwrites": 1}


def test_summarize():
    assert "already up to date" in setup_cog.summarize({}, [])
    text = setup_cog.summarize({"CreateRole": 3}, ["Emoji: 32"])
    assert "CreateRole: 3" in text and "Emoji: 32" in text


async def test_run_setup_on_empty_guild_runs_extra_steps():
    guild = fake_guild()
    bot = SimpleNamespace(config=Config())
    step = AsyncMock(return_value="extra done")
    summary = await setup_cog.run_setup(bot, guild, [step])
    spec = build_spec(Config())
    assert guild.create_role.await_count == len(spec.roles)
    assert guild.create_category.await_count == len(spec.categories)
    step.assert_awaited_once_with(bot, guild)
    assert "extra done" in summary


async def test_cog_registers_and_collects_steps_at_run_time():
    bot = MagicMock()
    cog = setup_cog.Setup(bot)
    assert cog.steps is None
    assert cog.setup_command.name == "setup"


def test_collect_steps_orders_cog_steps_after_emojis():
    async def a(bot, guild): ...
    async def b(bot, guild): ...

    cogs = {
        "Late": SimpleNamespace(setup_steps=((50, b),)),
        "Early": SimpleNamespace(setup_steps=((10, a),)),
        "None": SimpleNamespace(),
    }
    bot = SimpleNamespace(cogs=cogs)
    assert setup_cog.collect_steps(bot) == [setup_cog.team_emoji_step, a, b]


def test_archived_channels_are_not_live():
    archive, hockey = fake_category("Archive"), fake_category("Hockey")
    old = fake_channel("general", archive)
    guild = fake_guild(categories=[archive, hockey], channels=[old])
    assert setup_cog.live_channels(guild) == []
    snap = setup_cog.snapshot_guild(guild)
    assert "general" not in snap.locations


async def test_team_emoji_step(monkeypatch):
    guild = fake_guild()
    monkeypatch.setattr(setup_cog, "ensure_team_emojis", AsyncMock(return_value=3))
    assert await setup_cog.team_emoji_step(None, guild) == "Team emojis created: 3"
    monkeypatch.setattr(setup_cog, "ensure_team_emojis", AsyncMock(return_value=0))
    assert await setup_cog.team_emoji_step(None, guild) is None
    err = AsyncMock(side_effect=setup_cog.EmojiSlotsError("need 32"))
    monkeypatch.setattr(setup_cog, "ensure_team_emojis", err)
    assert "need 32" in await setup_cog.team_emoji_step(None, guild)


async def test_sync_keeps_member_overwrites():
    hockey = fake_category("Hockey")
    guild = fake_guild(categories=[hockey])
    member = MagicMock(spec=discord.Member)
    muted = discord.PermissionOverwrite(send_messages=False)
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    hidden = discord.PermissionOverwrite(view_channel=False)

    hockey.overwrites = {guild.default_role: hidden, member: muted}
    counts = await setup_cog.apply_actions(guild, [SyncOverwrites("Hockey", True, deny_all)])
    assert counts == {}  # roles already match; the member overwrite doesn't count
    hockey.edit.assert_not_awaited()

    hockey.overwrites = {member: muted}
    await setup_cog.apply_actions(guild, [SyncOverwrites("Hockey", True, deny_all)])
    sent = hockey.edit.await_args.kwargs["overwrites"]
    assert sent == {member: muted, guild.default_role: hidden}


async def test_failing_step_does_not_skip_later_steps():
    guild = fake_guild()
    bot = SimpleNamespace(config=Config())

    async def broken(bot, guild):
        raise FileNotFoundError("data/logos")

    later = AsyncMock(return_value="mutes restored")
    summary = await setup_cog.run_setup(bot, guild, [broken, later])
    later.assert_awaited_once()
    assert "broken failed: FileNotFoundError" in summary and "mutes restored" in summary


async def test_bot_role_allowed_where_everyone_is_denied():
    hockey, info = fake_category("Hockey"), fake_category("Information")
    guild = fake_guild(categories=[hockey, info])
    guild.self_role = fake_role("Vezina")
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    open_ = {EVERYONE: (frozenset({"view_channel"}), frozenset())}
    await setup_cog.apply_actions(
        guild,
        [SyncOverwrites("Hockey", True, deny_all), SyncOverwrites("Information", True, open_)],
    )
    sent = hockey.edit.await_args.kwargs["overwrites"]
    assert sent[guild.self_role].view_channel and sent[guild.self_role].manage_permissions
    assert guild.self_role not in info.edit.await_args.kwargs["overwrites"]
