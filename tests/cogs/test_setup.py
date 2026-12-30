import asyncio
from collections import Counter
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_category, fake_channel, fake_guild, fake_interaction, fake_role
from tests.layout.spec_lookup import channel_overwrites
from vezina import names
from vezina.cogs import setup as setup_cog
from vezina.config import Config, RolesConfig
from vezina.cutover import store as cutover_store
from vezina.layout.materialize import granted_flags, to_permission_overwrites
from vezina.layout.reconcile import (
    ArchiveChannel,
    CreateCategory,
    CreateChannel,
    CreateRole,
    DeleteCategory,
    MoveChannel,
    RenameCategory,
    RenameChannel,
    SyncOverwrites,
    SyncRoleColour,
    SyncRoleMentionable,
    SyncRolePermissions,
    reconcile,
)
from vezina.layout.spec import EVERYONE, OG_BLACKJACK, build_spec
from vezina.services import guild as guild_service
from vezina.services.guild import live_channels
from vezina.services.setup_lock import SETUP_RUNNING

CFG = Config()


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
    snap = setup_cog.snapshot_guild(guild, CFG)
    assert snap.roles == {EVERYONE, "Moderator"}
    assert snap.categories == {"Games": {"standings": "text"}, "Voice": {"vc-chat-1": "voice"}}
    assert snap.locations == {"standings": "Games", "vc-chat-1": "Voice", "loose": None}


def test_to_permission_overwrites_maps_roles_and_skips_unknown():
    everyone, mod = fake_role(EVERYONE), fake_role("Moderator", 1)
    senior = fake_role("Senior Mods", 2)
    mapping = {
        EVERYONE: (frozenset(), frozenset({"view_channel"})),
        "Moderator": (frozenset({"view_channel", "send_messages"}), frozenset()),
        "Ghost": (frozenset({"view_channel"}), frozenset()),
    }
    result = to_permission_overwrites(mapping, {EVERYONE: [everyone], "Moderator": [mod, senior]})
    assert result == {
        everyone: discord.PermissionOverwrite(view_channel=False),
        mod: discord.PermissionOverwrite(view_channel=True, send_messages=True),
        senior: discord.PermissionOverwrite(view_channel=True, send_messages=True),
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
    counts = await setup_cog.apply_actions(guild, actions, CFG)
    assert counts == {"CreateRole": 1, "CreateCategory": 1, "CreateChannel": 2}
    guild.create_role.assert_awaited_once()
    assert guild.create_role.await_args.kwargs["colour"] == discord.Colour(0x123456)
    assert guild.create_role.await_args.kwargs["permissions"] == discord.Permissions.none()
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
            MoveChannel("rules", "Information", deny_all),
            SyncOverwrites("Hockey", True, deny_all),
        ],
        CFG,
    )
    # one edit moves the channel and sets its overwrites
    rules.edit.assert_awaited_once()
    kwargs = rules.edit.await_args.kwargs
    assert kwargs["category"] is info
    assert kwargs["overwrites"][guild.default_role].view_channel is False
    hockey.edit.assert_not_awaited()
    assert counts == {"MoveChannel": 1}


def test_summarize():
    assert "already up to date" in setup_cog.summarize(Counter(), [])
    text = setup_cog.summarize(Counter({"CreateRole": 3}), ["Emoji: 32"])
    assert "CreateRole: 3" in text and "Emoji: 32" in text


async def test_run_setup_on_empty_guild_runs_extra_steps(db):
    guild = fake_guild()
    bot = SimpleNamespace(db=db, config=Config())
    step = AsyncMock(return_value="extra done")
    summary = await setup_cog.run_setup(bot, guild, [step])
    spec = build_spec(Config())
    assert guild.create_role.await_count == len(spec.roles)
    assert guild.create_category.await_count == len(spec.categories)
    step.assert_awaited_once_with(bot, guild)
    assert "extra done" in summary


async def test_a_long_multi_line_step_is_cut_line_by_line(db):
    """A step's lines are kept one by one: an over-long reply drops its last
    lines ("…and N more"), not the whole step's output."""
    guild = fake_guild()
    bot = SimpleNamespace(db=db, config=Config())
    lines = [f"⚠️ note {i}: " + "x" * 80 for i in range(40)]
    step = AsyncMock(return_value="\n".join(lines))
    summary = await setup_cog.run_setup(bot, guild, [step])
    assert len(summary) <= 2000
    assert lines[0] in summary and "more" in summary.splitlines()[-1]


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
    assert live_channels(guild) == []
    snap = setup_cog.snapshot_guild(guild, CFG)
    assert "general" not in snap.locations


async def test_team_emoji_step(monkeypatch):
    guild = fake_guild()
    monkeypatch.setattr(setup_cog, "ensure_team_emojis", AsyncMock(return_value=3))
    assert await setup_cog.team_emoji_step(None, guild) == "Team emojis created: 3"
    monkeypatch.setattr(setup_cog, "ensure_team_emojis", AsyncMock(return_value=0))
    assert await setup_cog.team_emoji_step(None, guild) is None
    err = AsyncMock(side_effect=setup_cog.EmojiSlotsError("need 32"))
    monkeypatch.setattr(setup_cog, "ensure_team_emojis", err)
    assert "need 32" in (await setup_cog.team_emoji_step(None, guild) or "")


async def test_sync_keeps_member_overwrites():
    hockey = fake_category("Hockey")
    guild = fake_guild(categories=[hockey])
    member = MagicMock(spec=discord.Member)
    muted = discord.PermissionOverwrite(send_messages=False)
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    hidden = discord.PermissionOverwrite(view_channel=False)

    hockey.overwrites = {guild.default_role: hidden, member: muted}
    counts = await setup_cog.apply_actions(guild, [SyncOverwrites("Hockey", True, deny_all)], CFG)
    assert counts == {}  # roles already match; the member overwrite doesn't count
    hockey.edit.assert_not_awaited()

    hockey.overwrites = {member: muted}
    await setup_cog.apply_actions(guild, [SyncOverwrites("Hockey", True, deny_all)], CFG)
    sent = hockey.edit.await_args.kwargs["overwrites"]
    assert sent == {member: muted, guild.default_role: hidden}


async def test_failing_step_does_not_skip_later_steps(db):
    guild = fake_guild()
    bot = SimpleNamespace(db=db, config=Config())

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
        CFG,
    )
    sent = hockey.edit.await_args.kwargs["overwrites"]
    assert sent[guild.self_role].view_channel and sent[guild.self_role].manage_channels
    assert sent[guild.self_role].manage_permissions is None  # only an Administrator may grant it
    assert guild.self_role not in info.edit.await_args.kwargs["overwrites"]


async def test_setup_uses_moderator_id_role_whatever_its_name(db):
    """moderator_id set: no new "Moderator" role, staff access goes to the configured
    role, not to a same-named lookalike."""
    staff, lookalike = fake_role("Staff", 77), fake_role("Moderator", 78)
    guild = fake_guild(roles=[staff, lookalike])
    bot = SimpleNamespace(db=db, config=Config(roles=RolesConfig(moderator_id=77)))
    await setup_cog.run_setup(bot, guild, [])
    created = [c.kwargs["name"] for c in guild.create_role.await_args_list]
    assert "Moderator" not in created
    staff_kwargs = next(
        c.kwargs for c in guild.create_category.await_args_list if c.args == ("Staff",)
    )
    assert staff_kwargs["overwrites"][staff].view_channel is True
    assert lookalike not in staff_kwargs["overwrites"]


async def test_setup_doesnt_create_moderator_when_configured_id_is_missing(db):
    guild = fake_guild(roles=[fake_role("Moderator", 78)])
    bot = SimpleNamespace(db=db, config=Config(roles=RolesConfig(moderator_id=77)))
    summary = await setup_cog.run_setup(bot, guild, [])
    created = [c.kwargs["name"] for c in guild.create_role.await_args_list]
    assert "Moderator" not in created
    staff_kwargs = next(
        c.kwargs for c in guild.create_category.await_args_list if c.args == ("Staff",)
    )
    assert all(r.name != "Moderator" for r in staff_kwargs["overwrites"])
    assert "No role has the moderator role ID 77" in summary


TWO_MODS = Config(roles=RolesConfig(moderator_id=77, moderator_ids=(88,)))


def staff_role(name, role_id, **perms):
    """A configured moderator role whose edit(permissions=) the cache shows."""
    role = fake_role(name, role_id)
    role.permissions = discord.Permissions(**perms)
    role.colour = discord.Colour(0x123456)

    async def edit(**kwargs):
        role.permissions = kwargs.get("permissions", role.permissions)

    role.edit = AsyncMock(side_effect=edit)
    return role


def keeps_overwrites(target):
    """edit(overwrites=) that the cache shows, as Discord would."""

    async def edit(**kwargs):
        target.overwrites = kwargs["overwrites"]

    target.edit = AsyncMock(side_effect=edit)


def layout_guild(*roles):
    """A guild holding the whole layout (the Staff category and #rules included),
    and `roles` with the spec's other roles."""
    spec = build_spec(TWO_MODS)
    categories = {c.name: fake_category(c.name) for c in spec.categories}
    channels = [
        fake_channel(ch.name, categories[c.name], discord.VoiceChannel)
        if ch.kind == "voice"
        else fake_channel(ch.name, categories[c.name])
        for c in spec.categories
        for ch in c.channels
    ]
    others = [fake_role(r.name, 1000 + i) for i, r in enumerate(spec.roles[1:])]
    for role in others:
        role.permissions = discord.Permissions.none()
        role.colour = discord.Colour(next(r.color for r in spec.roles if r.name == role.name))
    guild = fake_guild(
        roles=[*roles, *others], categories=list(categories.values()), channels=channels
    )
    guild.default_role.permissions = discord.Permissions.none()
    guild.default_role.colour = discord.Colour(0)
    guild.me = bot_member(administrator=True)
    for target in [*categories.values(), *channels]:
        keeps_overwrites(target)
    return guild, categories, {c.name: c for c in channels}


async def test_every_moderator_role_gets_the_moderator_overwrites_and_keeps_them(db):
    """Two moderator roles (`moderator_id` + `moderator_ids`): the Staff category
    and a read-only channel give both the moderator's access, and a second
    /setup changes nothing (it doesn't strip the second role's overwrite)."""
    main, senior = staff_role("Staff", 77), staff_role("Senior Mods", 88)
    guild, categories, channels = layout_guild(main, senior)
    bot = SimpleNamespace(db=db, config=TWO_MODS)

    await setup_cog.run_setup(bot, guild, [])

    staff = categories["Staff"].overwrites
    rules = channels["rules"].overwrites
    for role in (main, senior):
        assert staff[role].view_channel is True
        assert rules[role].view_channel is True and rules[role].send_messages is True
    assert staff[guild.default_role].view_channel is False
    for target in [*categories.values(), *channels.values()]:
        target.edit.reset_mock()

    summary = await setup_cog.run_setup(bot, guild, [])

    assert "Layout already up to date." in summary
    assert not [t for t in [*categories.values(), *channels.values()] if t.edit.await_count]
    assert senior in categories["Staff"].overwrites


async def test_setup_opens_the_freaks_voice_channels_to_og_blackjack_only(db):
    """An existing server without the OG Blackjack role: /setup creates it (no
    permissions, not mentionable) and limits freaks-1/2 to it (moderators keep
    access, the exiled stay out); the other voice channels stay public. A
    second run changes nothing."""
    main, senior = staff_role("Staff", 77), staff_role("Senior Mods", 88)
    guild, _, channels = layout_guild(main, senior)
    guild.roles = [r for r in guild.roles if r.name != OG_BLACKJACK]

    def create_role(name, **kw):
        role = fake_role(name, 5000)
        role.permissions, role.colour = kw["permissions"], kw["colour"]
        guild.roles.append(role)
        return role

    guild.create_role.side_effect = create_role
    bot = SimpleNamespace(db=db, config=TWO_MODS)

    await setup_cog.run_setup(bot, guild, [])

    guild.create_role.assert_awaited_once()
    kwargs = guild.create_role.await_args.kwargs
    assert kwargs["name"] == OG_BLACKJACK
    assert kwargs["permissions"] == discord.Permissions.none()
    assert not kwargs["mentionable"] and not kwargs["hoist"]
    og = guild.roles[-1]
    exiled = next(r for r in guild.roles if r.name == TWO_MODS.roles.exiled)
    for name in names.OG_VOICE_CHANNELS:
        ow = channels[name].overwrites
        assert ow[guild.default_role].view_channel is False
        assert ow[og].view_channel is True
        assert ow[main].view_channel is True and ow[senior].view_channel is True
        assert ow[exiled].view_channel is False
    for name in set(names.VOICE_CHANNELS) - set(names.OG_VOICE_CHANNELS):
        ow = channels[name].overwrites
        assert og not in ow
        assert guild.default_role not in ow
        assert ow[exiled].view_channel is False
    for channel in channels.values():
        channel.edit.reset_mock()

    summary = await setup_cog.run_setup(bot, guild, [])

    assert "Layout already up to date." in summary
    guild.create_role.assert_awaited_once()
    assert not [c for c in channels.values() if c.edit.await_count]


async def test_every_moderator_role_gets_the_moderator_permissions(db):
    main = staff_role("Staff", 77, manage_guild=True)
    senior = staff_role("Senior Mods", 88, manage_guild=True, kick_members=True)
    guild = fake_guild(roles=[main, senior])
    guild.me = bot_member(administrator=True)
    spec = build_spec(TWO_MODS)
    snap = setup_cog.snapshot_guild(guild, TWO_MODS)
    assert snap.role_perms[CFG.roles.moderator] >= {"manage_guild"}
    assert CFG.roles.moderator not in snap.role_colours  # configured roles keep theirs
    [sync] = [a for a in reconcile(spec, snap) if isinstance(a, SyncRolePermissions)]

    await setup_cog.apply_actions(guild, [sync], TWO_MODS)

    for role in (main, senior):
        granted = role.edit.await_args.kwargs["permissions"]
        assert granted.manage_messages and granted.moderate_members and granted.manage_events
        assert granted.manage_guild
    assert senior.edit.await_args.kwargs["permissions"].kick_members  # never removes any


async def test_a_missing_second_moderator_role_is_not_created_and_is_noted(db):
    main = staff_role("Staff", 77)
    guild = fake_guild(roles=[main])
    bot = SimpleNamespace(db=db, config=TWO_MODS)
    summary = await setup_cog.run_setup(bot, guild, [])
    created = [c.kwargs["name"] for c in guild.create_role.await_args_list]
    assert "Moderator" not in created
    assert "No role has the moderator role ID 88" in summary
    assert "moderator role ID 77" not in summary
    staff_kwargs = next(
        c.kwargs for c in guild.create_category.await_args_list if c.args == ("Staff",)
    )
    assert staff_kwargs["overwrites"][main].view_channel is True


def bot_member(**perms):
    return SimpleNamespace(guild_permissions=discord.Permissions(**perms))


async def test_role_permissions_granted_where_the_bot_can_and_noted_otherwise():
    mod = fake_role("Moderator")
    mod.permissions = discord.Permissions(send_messages=True)
    mod.edit = AsyncMock()
    guild = fake_guild(roles=[mod])
    guild.me = bot_member(manage_messages=True, moderate_members=True)
    wanted = frozenset({"manage_guild", "manage_messages", "moderate_members"})
    notes: list[str] = []
    counts = await setup_cog.apply_actions(
        guild, [SyncRolePermissions("Moderator", wanted)], CFG, notes
    )
    assert counts == {"SyncRolePermissions": 1}
    granted = mod.edit.await_args.kwargs["permissions"]
    assert granted.manage_messages and granted.moderate_members and granted.send_messages
    assert not granted.manage_guild  # the bot doesn't hold it, so it can't grant it
    assert notes == ["⚠️ Give the Moderator role Manage Server yourself (Server Settings → Roles)."]


def invited_bot(**changes: bool) -> SimpleNamespace:
    """guild.me invited with BOT_PERMISSIONS, plus thread creation from a default
    @everyone, with `changes` applied."""
    from vezina.bot import BOT_PERMISSIONS

    perms = discord.Permissions(BOT_PERMISSIONS.value)
    perms.update(create_public_threads=True, create_private_threads=True, **changes)
    return SimpleNamespace(guild_permissions=perms)


def test_granted_flags_include_aliases():
    flags = granted_flags(discord.Permissions(view_channel=True, manage_roles=True))
    assert {"view_channel", "read_messages", "manage_roles", "manage_permissions"} <= flags
    assert "send_messages" not in flags


async def test_overwrite_flags_the_bot_lacks_are_left_out_and_noted():
    """An install invited before Use External Apps was asked for: Discord would
    refuse the whole overwrite edit (403), so /setup sets the rest and says so."""
    rules = fake_channel("rules", fake_category("Information"))
    welcome = fake_channel("welcome", fake_category("Information"))
    guild = fake_guild(roles=[fake_role(CFG.roles.unverified)], channels=[rules, welcome])
    guild.me = invited_bot(use_external_apps=False)
    spec = build_spec(CFG)
    ow = channel_overwrites(spec, "rules")
    assert ow is not None and "use_external_apps" in ow[EVERYONE][1]
    notes: list[str] = []
    counts = await setup_cog.apply_actions(
        guild,
        [SyncOverwrites("rules", False, ow), SyncOverwrites("welcome", False, ow)],
        CFG,
        notes,
    )
    assert counts == {"SyncOverwrites": 2}
    sent = rules.edit.await_args.kwargs["overwrites"]
    assert sent[guild.default_role].send_messages is False
    assert sent[guild.default_role].view_channel is None  # public; read-only
    assert all(o.use_external_apps is None for o in sent.values())
    unverified = next(r for r in sent if r.name == CFG.roles.unverified)
    assert sent[unverified].view_channel is True  # the rest of its overwrite stays
    assert notes == [  # once, however many overwrites it was left out of
        "⚠️ Give the bot's role Use External Apps (Server Settings → Roles) and re-run "
        "/setup: without it, /setup can't set it in channel permissions."
    ]


async def test_overwrite_flags_the_bot_holds_are_set():
    rules = fake_channel("rules", fake_category("Information"))
    guild = fake_guild(roles=[fake_role(CFG.roles.unverified)], channels=[rules])
    guild.me = invited_bot()
    ow = channel_overwrites(build_spec(CFG), "rules")
    assert ow is not None
    notes: list[str] = []
    await setup_cog.apply_actions(guild, [SyncOverwrites("rules", False, ow)], CFG, notes)
    sent = rules.edit.await_args.kwargs["overwrites"]
    assert sent[guild.default_role].use_external_apps is False
    unverified = next(r for r in sent if r.name == CFG.roles.unverified)
    assert sent[unverified].use_external_apps is False
    assert notes == []


async def test_role_permissions_above_the_bot_are_noted():
    mod = fake_role("Moderator")
    mod.permissions = discord.Permissions()
    mod.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "above"))
    guild = fake_guild(roles=[mod])
    guild.me = bot_member(administrator=True)
    notes: list[str] = []
    counts = await setup_cog.apply_actions(
        guild, [SyncRolePermissions("Moderator", frozenset({"manage_messages"}))], CFG, notes
    )
    assert counts == {} and "Manage Messages" in notes[0]


def test_setup_is_admin_only():
    from vezina import permissions

    assert setup_cog.Setup.setup_command.default_permissions == permissions.ADMIN


async def test_role_recoloured_and_a_role_above_the_bot_noted():
    tm = fake_role("Team Moderator")
    tm.edit = AsyncMock()
    high = fake_role("Moderator")
    high.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "above"))
    guild = fake_guild(roles=[tm, high])
    notes: list[str] = []
    counts = await setup_cog.apply_actions(
        guild,
        [SyncRoleColour("Team Moderator", 0x95A5A6), SyncRoleColour("Moderator", 0x2ECC71)],
        CFG,
        notes,
    )
    assert counts == {"SyncRoleColour": 1}
    assert tm.edit.await_args.kwargs["colour"].value == 0x95A5A6
    assert notes == [
        "⚠️ Set the Moderator role's colour to #2ECC71 yourself (Server Settings → Roles)."
    ]


def test_snapshot_records_colours_but_not_a_configured_staff_role():
    from vezina.config import Config, RolesConfig

    tm = fake_role("Team Moderator")
    tm.colour = discord.Colour(0xF1C40F)
    staff = fake_role("Staff", 77)
    staff.colour = discord.Colour(0x123456)
    guild = fake_guild(roles=[tm, staff])
    snap = setup_cog.snapshot_guild(guild, Config(roles=RolesConfig(moderator_id=77)))
    assert snap.role_colours["Team Moderator"] == 0xF1C40F
    assert CFG.roles.moderator not in snap.role_colours  # the spec's name for the staff role


def test_snapshot_records_unmentionable_roles_but_never_the_moderators():
    """vezina-gcm.5 (V-11): whether staff roles may be mentioned is the server's."""
    tor, bos, mod = (
        fake_role("Toronto Maple Leafs"),
        fake_role("Boston Bruins"),
        fake_role("Moderator"),
    )
    tor.mentionable, bos.mentionable, mod.mentionable = False, True, False
    snap = setup_cog.snapshot_guild(fake_guild(roles=[tor, bos, mod]), CFG)
    assert "Toronto Maple Leafs" in snap.unmentionable
    assert not {"Boston Bruins", CFG.roles.moderator} & snap.unmentionable


async def test_team_role_made_mentionable_and_a_role_above_the_bot_noted():
    tor, bos = fake_role("Toronto Maple Leafs"), fake_role("Boston Bruins")
    tor.mentionable = bos.mentionable = False
    tor.edit = AsyncMock()
    bos.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "above"))
    notes: list[str] = []
    counts = await setup_cog.apply_actions(
        fake_guild(roles=[tor, bos]),
        [SyncRoleMentionable("Toronto Maple Leafs"), SyncRoleMentionable("Boston Bruins")],
        CFG,
        notes,
    )
    assert counts == {"SyncRoleMentionable": 1}
    assert tor.edit.await_args.kwargs["mentionable"] is True
    assert notes == [
        '⚠️ Turn on "Allow anyone to @mention this role" for the Boston Bruins role '
        "yourself (Server Settings → Roles)."
    ]


def test_summary_fits_a_discord_message():
    notes = [  # every team role above the bot's
        f"⚠️ Set the Team {i} role's colour to #ABCDEF yourself (Server Settings → Roles)."
        for i in range(40)
    ]
    text = setup_cog.summarize(Counter({"CreateRole": 3}), notes)
    assert len(text) <= 2000 and text.startswith("**Setup complete**") and "more" in text


async def test_a_second_setup_is_refused_while_one_runs(monkeypatch):
    """Two overlapping runs would both create the missing roles, channels and
    guides: the second is refused, not queued."""
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow(bot, guild, steps):
        started.set()
        await finish.wait()
        return "**Setup complete**"

    replies = AsyncMock()
    monkeypatch.setattr(setup_cog, "reply_late", replies)
    run = AsyncMock(side_effect=slow)
    monkeypatch.setattr(setup_cog, "run_setup", run)
    cog = setup_cog.Setup(MagicMock(), steps=[])
    command: Any = setup_cog.Setup.setup_command
    first = fake_interaction(guild=fake_guild())
    running = asyncio.create_task(command.callback(cog, first))
    await started.wait()
    second = fake_interaction(guild=fake_guild())
    await asyncio.wait_for(command.callback(cog, second), 5)  # refused, not queued behind
    assert second.sent == [(SETUP_RUNNING, {"ephemeral": True})]
    finish.set()
    await running
    replies.assert_awaited_once_with(first, "**Setup complete**")
    third = fake_interaction(guild=fake_guild())
    await command.callback(cog, third)
    assert run.await_count == 2  # the lock is free again once a run ends


async def test_setup_command_replies_late_and_reports_failure(monkeypatch):
    replies = AsyncMock()
    monkeypatch.setattr(setup_cog, "reply_late", replies)
    interaction = fake_interaction(guild=fake_guild())
    cog = setup_cog.Setup(MagicMock(), steps=[])
    monkeypatch.setattr(setup_cog, "run_setup", AsyncMock(return_value="**Setup complete**"))
    await setup_cog.Setup.setup_command.callback(cog, interaction)  # type: ignore[arg-type]
    replies.assert_awaited_once_with(interaction, "**Setup complete**")
    interaction.response.reset()
    monkeypatch.setattr(setup_cog, "run_setup", AsyncMock(side_effect=discord.ClientException()))
    await setup_cog.Setup.setup_command.callback(cog, interaction)  # type: ignore[arg-type]
    assert replies.await_args is not None
    assert "failed part way (ClientException)" in replies.await_args.args[1]


def test_legacy_and_archive_channels_are_not_live():
    legacy, legacy2, archive = (
        fake_category("Legacy"),
        fake_category("Legacy 2"),
        fake_category("Archive"),
    )
    hockey = fake_category("Hockey")
    old = fake_channel("old-general", legacy)
    parked = [old, fake_channel("general", legacy2), fake_channel("x", archive)]
    live = fake_channel("general", hockey)
    guild = fake_guild(categories=[legacy, legacy2, archive, hockey], channels=[*parked, live])
    assert live_channels(guild) == [live]
    assert setup_cog.snapshot_guild(guild, CFG).locations == {"general": "Hockey"}


def renamable(role):
    """edit(name=) that the cache shows at once, as the gateway would."""

    async def edit(**kwargs):
        role.name = kwargs.get("name", role.name)

    role.edit = AsyncMock(side_effect=edit)
    return role


async def test_setup_reuses_the_servers_team_roles(db):
    leafs = renamable(fake_role("maple leafs", 11))
    habs = renamable(fake_role("Habs", 12))
    rangers = renamable(fake_role("NYR", 13))
    bruins = fake_role("Boston Bruins", 14)  # already Vezina's: used as it is
    other = renamable(fake_role("Bruins", 15))
    guild = fake_guild(roles=[leafs, habs, rangers, bruins, other])
    await cutover_store.set_team_role(db, 12, "MTL")
    bot = SimpleNamespace(db=db, config=Config())
    summary = await setup_cog.run_setup(bot, guild, [])
    assert (leafs.name, habs.name, rangers.name) == (
        "Toronto Maple Leafs",
        "Montréal Canadiens",
        "New York Rangers",
    )
    other.edit.assert_not_awaited()
    created = {c.kwargs["name"] for c in guild.create_role.await_args_list}
    assert not created & {"Toronto Maple Leafs", "Montréal Canadiens", "Boston Bruins"}
    assert "Team roles reused: 3" in summary


async def test_team_role_names_must_match_one_role_only(db):
    a, b = fake_role("Stars", 1), fake_role("stars", 2)
    guild = fake_guild(roles=[a, b])
    assert await setup_cog.planned_team_roles(SimpleNamespace(db=db), guild) == []


async def test_failed_team_role_rename_is_noted(db):
    leafs = fake_role("Leafs", 11)
    leafs.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing"))
    guild = fake_guild(roles=[leafs])
    await cutover_store.set_team_role(db, 11, "TOR")
    bot = SimpleNamespace(db=db, config=Config())
    lines, settled = await setup_cog.adopt_team_roles(bot, guild)
    assert settled and "@Leafs not renamed to @Toronto Maple Leafs" in lines[0]


async def test_adopted_team_role_loses_its_permissions_and_is_logged(db):
    leafs = renamable(fake_role("Leafs", 11))
    guild = fake_guild(roles=[leafs])
    await cutover_store.set_team_role(db, 11, "TOR")
    bot = SimpleNamespace(db=db, config=Config(), journal=MagicMock())
    lines, settled = await setup_cog.adopt_team_roles(bot, guild)
    assert settled and lines == ["Team roles reused: 1"]
    assert leafs.edit.await_args.kwargs["permissions"] == discord.Permissions.none()
    assert bot.journal.write.call_args.args[0] == "team_role_adopted"
    assert bot.journal.write.call_args.kwargs["team"] == "TOR"


async def test_privileged_role_is_not_adopted(db):
    mods = renamable(fake_role("Leafs", 11))
    mods.permissions = discord.Permissions(ban_members=True)
    guild = fake_guild(roles=[mods])
    await cutover_store.set_team_role(db, 11, "TOR")
    bot = SimpleNamespace(db=db, config=Config())
    lines, settled = await setup_cog.adopt_team_roles(bot, guild)
    assert settled and "@Leafs not made @Toronto Maple Leafs: it holds Ban Members" in lines[0]
    mods.edit.assert_not_awaited()
    assert mods.name == "Leafs"


async def test_stale_role_cache_stops_setup(db, monkeypatch):
    leafs = fake_role("Leafs", 11)
    leafs.edit = AsyncMock()  # Discord accepted it; the cache never shows it
    guild = fake_guild(roles=[leafs])
    await cutover_store.set_team_role(db, 11, "TOR")
    monkeypatch.setattr(guild_service.asyncio, "sleep", AsyncMock())
    summary = await setup_cog.run_setup(SimpleNamespace(db=db, config=Config()), guild, [])
    assert "rerun /setup" in summary
    guild.create_role.assert_not_awaited()


async def test_refused_layout_action_is_named_and_stops_setup(db):
    guild = fake_guild()
    guild.create_category.side_effect = discord.Forbidden(
        MagicMock(status=403), {"message": "Missing Permissions", "code": 50013}
    )
    step = AsyncMock(return_value="step ran")
    summary = await setup_cog.run_setup(SimpleNamespace(db=db, config=Config()), guild, [step])
    assert "Setup stopped at CreateCategory Information: Missing Permissions" in summary
    step.assert_not_awaited()


def formerly_named_books() -> tuple[MagicMock, MagicMock]:
    """(the Stocks category, its channel still under #the-books' former name)."""
    stocks = fake_category(names.STOCKS)
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    return stocks, fake_channel(former, stocks, channel_id=77)


async def test_apply_rename_edits_name_and_overwrites_in_one_edit():
    stocks, books = formerly_named_books()
    guild = fake_guild(categories=[stocks], channels=[books])
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    counts = await setup_cog.apply_actions(
        guild,
        [
            RenameChannel(books.name, names.THE_BOOKS, names.STOCKS, deny_all),
            SyncOverwrites(names.THE_BOOKS, False, deny_all),  # tracked by its new name
        ],
        CFG,
    )
    assert counts == {"RenameChannel": 1, "SyncOverwrites": 1}
    first = books.edit.await_args_list[0].kwargs
    assert first["name"] == names.THE_BOOKS
    assert first["overwrites"][guild.default_role].view_channel is False


async def test_apply_category_rename_edits_name_and_overwrites_in_one_edit():
    [former] = names.FORMER_NAMES[names.STOCKS]
    old = fake_category(former)
    books = fake_channel(names.THE_BOOKS, old, channel_id=77)
    guild = fake_guild(categories=[old], channels=[books])
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    counts = await setup_cog.apply_actions(
        guild,
        [
            RenameCategory(former, names.STOCKS, deny_all),
            SyncOverwrites(names.STOCKS, True, deny_all),  # tracked by its new name
        ],
        CFG,
    )
    assert counts["RenameCategory"] == 1
    first = old.edit.await_args_list[0].kwargs
    assert first["name"] == names.STOCKS
    assert first["overwrites"][guild.default_role].view_channel is False
    books.edit.assert_not_awaited()  # its channels go with it


@pytest.mark.parametrize("namesake_first", [False, True])
async def test_apply_rename_skips_a_namesake_in_another_category(namesake_first):
    """vezina-gcm.5 (V-04): staff's own #stocks-chat elsewhere (listed before
    or after) keeps its name and overwrites; the one in Stocks is renamed."""
    stocks, books = formerly_named_books()
    staff = fake_category(names.STAFF)
    namesake = fake_channel(books.name, staff, channel_id=88)
    channels = [namesake, books] if namesake_first else [books, namesake]
    guild = fake_guild(categories=[stocks, staff], channels=channels)
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    counts = await setup_cog.apply_actions(
        guild,
        [
            RenameChannel(books.name, names.THE_BOOKS, names.STOCKS, deny_all),
            SyncOverwrites(names.THE_BOOKS, False, deny_all),
        ],
        CFG,
    )
    assert counts == {"RenameChannel": 1, "SyncOverwrites": 1}
    namesake.edit.assert_not_awaited()
    assert books.edit.await_args_list[0].kwargs["name"] == names.THE_BOOKS


async def test_setup_renames_the_old_channel_in_place(db):
    """vezina-ftg: #the-books is the old channel renamed (same id, history and
    pins), never a second channel; the steps run once the cache shows it."""
    stocks, books = formerly_named_books()
    books.edit.side_effect = lambda **kw: setattr(books, "name", kw.get("name", books.name))
    guild = fake_guild(categories=[stocks], channels=[books])
    seen: list[str] = []

    async def step(bot, guild):
        seen.extend(c.name for c in guild.text_channels)

    summary = await setup_cog.run_setup(SimpleNamespace(db=db, config=Config()), guild, [step])
    assert "RenameChannel: 1" in summary
    created = [c.args[0] for c in guild.create_text_channel.await_args_list]
    assert names.THE_BOOKS not in created and books.name not in created
    assert books.name == names.THE_BOOKS and books.id == 77
    assert seen == [names.THE_BOOKS]


async def test_setup_notes_a_rename_the_cache_never_shows(db, monkeypatch):
    stocks, books = formerly_named_books()  # edit accepted; the cache keeps the old name
    guild = fake_guild(categories=[stocks], channels=[books])
    monkeypatch.setattr(guild_service.asyncio, "sleep", AsyncMock())
    step = AsyncMock(return_value="step ran")
    summary = await setup_cog.run_setup(SimpleNamespace(db=db, config=Config()), guild, [step])
    assert "slow to show the renamed channels: rerun /setup" in summary
    assert "step ran" in summary  # the other channels' steps still run


# --- vezina-ll0: retired channels archived, retired categories deleted once empty ---


def follows_edits(guild, channel) -> None:
    """Make `channel.edit` show in the fake guild as Discord's update would:
    its new name and category."""

    def edit(**kw):
        channel.name = kw.get("name", channel.name)
        channel.category = kw.get("category", channel.category)

    channel.edit.side_effect = edit


def follows_deletes(guild, category) -> None:
    def delete(**_kw):
        guild.categories.remove(category)
        guild.channels.remove(category)

    category.delete.side_effect = delete


async def test_apply_rename_that_moved_renames_and_moves_in_one_edit():
    news_cat, info = fake_category(names.NEWS_CATEGORY), fake_category(names.INFORMATION)
    [former] = names.FORMER_NAMES[names.NEWS]
    feed = fake_channel(former, news_cat, channel_id=5)
    guild = fake_guild(categories=[news_cat, info], channels=[feed])
    deny_all = {EVERYONE: (frozenset(), frozenset({"view_channel"}))}
    counts = await setup_cog.apply_actions(
        guild,
        [
            RenameChannel(former, names.NEWS, names.INFORMATION, deny_all, names.NEWS_CATEGORY),
            DeleteCategory(names.NEWS_CATEGORY),  # the cache still shows #news-feed in it
        ],
        CFG,
    )
    assert counts == {"RenameChannel": 1, "DeleteCategory": 1}
    feed.edit.assert_awaited_once()
    kwargs = feed.edit.await_args.kwargs
    assert (kwargs["name"], kwargs["category"]) == (names.NEWS, info)
    assert kwargs["overwrites"][guild.default_role].view_channel is False
    news_cat.delete.assert_awaited_once()


async def test_apply_archives_a_retired_channel_to_keep(db):
    info, archive = fake_category(names.INFORMATION), fake_category(names.ARCHIVE)
    help_channel = fake_channel(names.HELP, info, channel_id=9)
    guild = fake_guild(categories=[info, archive], channels=[help_channel])
    counts = await setup_cog.apply_actions(
        guild, [ArchiveChannel(names.HELP, names.INFORMATION)], CFG, db=db
    )
    assert counts == {"ArchiveChannel": 1}
    assert help_channel.edit.await_args.kwargs["category"] is archive
    help_channel.delete.assert_not_awaited()
    assert await db.fetchall("SELECT * FROM archived_channels") == []  # never pruned


async def test_apply_archive_skips_a_namesake_elsewhere(db):
    staff, archive = fake_category(names.STAFF), fake_category(names.ARCHIVE)
    namesake = fake_channel(names.HELP, staff, channel_id=9)
    guild = fake_guild(categories=[staff, archive], channels=[namesake])
    counts = await setup_cog.apply_actions(
        guild, [ArchiveChannel(names.HELP, names.INFORMATION)], CFG, db=db
    )
    assert counts == {}
    namesake.edit.assert_not_awaited()


async def test_retired_category_still_holding_a_channel_is_kept_and_noted():
    zones = fake_category(names.SPECIAL_ZONES)
    politics = fake_channel("politics", zones, channel_id=3)
    guild = fake_guild(categories=[zones], channels=[politics])
    notes: list[str] = []
    counts = await setup_cog.apply_actions(guild, [DeleteCategory(names.SPECIAL_ZONES)], CFG, notes)
    assert counts == {}
    zones.delete.assert_not_awaited()
    assert notes == [
        "⚠️ The Special Zones category is no longer used but still holds #politics: "
        "move them elsewhere or into Archive, then rerun /setup to delete it."
    ]


def existing_server() -> tuple[Any, dict[str, Any]]:
    """A 1.2-rc9 server: #help, Roles, News, Special Zones and the voice
    channels' text chats. Edits and deletes show in the fake guild."""
    cats = {
        n: fake_category(n)
        for n in (
            names.INFORMATION,
            names.ROLES_CATEGORY,
            names.NEWS_CATEGORY,
            names.SPECIAL_ZONES,
            names.VOICE,
            names.ARCHIVE,
        )
    }
    chans = {
        names.HELP: fake_channel(names.HELP, cats[names.INFORMATION], channel_id=1),
        names.TEAM_SELECT: fake_channel(
            names.TEAM_SELECT, cats[names.ROLES_CATEGORY], channel_id=2
        ),
        names.ROLE_SELECT: fake_channel(
            names.ROLE_SELECT, cats[names.ROLES_CATEGORY], channel_id=3
        ),
        "news-feed": fake_channel("news-feed", cats[names.NEWS_CATEGORY], channel_id=4),
        names.WOMEN_IN_HOCKEY: fake_channel(
            names.WOMEN_IN_HOCKEY, cats[names.SPECIAL_ZONES], channel_id=5
        ),
        "gaming-1": fake_channel("gaming-1", cats[names.VOICE], discord.VoiceChannel, channel_id=6),
        "gaming-1-text": fake_channel("gaming-1-text", cats[names.VOICE], channel_id=7),
    }
    guild = fake_guild(categories=list(cats.values()), channels=list(chans.values()))
    for channel in chans.values():
        follows_edits(guild, channel)
    for category in cats.values():
        follows_deletes(guild, category)
    return guild, {**cats, **chans}


async def test_setup_on_an_existing_server_retires_the_old_layout_once(db):
    """vezina-ll0: /setup renames #news-feed to #news and moves it, the select
    channels move to Information, #help, #women-in-hockey and #gaming-1-text
    are archived (never deleted), and Roles, News and Special Zones, empty
    now, are deleted; Voice and #gaming-1 stay. A second run retires nothing."""
    guild, got = existing_server()
    bot = SimpleNamespace(db=db, config=Config())
    summary = await setup_cog.run_setup(bot, guild, [])
    for line in ("RenameChannel: 1", "ArchiveChannel: 3", "DeleteCategory: 3", "MoveChannel: 2"):
        assert line in summary
    info, archive = got[names.INFORMATION], got[names.ARCHIVE]
    assert (got["news-feed"].name, got["news-feed"].category) == (names.NEWS, info)
    assert got[names.TEAM_SELECT].category is info and got[names.ROLE_SELECT].category is info
    for name in (names.HELP, names.WOMEN_IN_HOCKEY, "gaming-1-text"):
        assert got[name].category is archive
        got[name].delete.assert_not_awaited()
    assert got["gaming-1"].category is got[names.VOICE]
    assert {c.name for c in guild.categories} == {names.INFORMATION, names.VOICE, names.ARCHIVE}
    created = [c.args[0] for c in guild.create_text_channel.await_args_list]
    assert not {names.NEWS, names.TEAM_SELECT, names.ROLE_SELECT} & set(created)
    assert "⚠️" not in summary

    again = await setup_cog.run_setup(bot, guild, [])
    for kind in ("RenameChannel", "ArchiveChannel", "DeleteCategory", "MoveChannel"):
        assert kind not in again
