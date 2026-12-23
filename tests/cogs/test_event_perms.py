from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_category, fake_channel, fake_guild, fake_member, fake_role
from vezina.cogs import event_perms as cog_mod
from vezina.config import Config
from vezina.roles.events_lockdown import HELD_BY_BOT

EVENTS = {"create_events": True, "manage_events": True}


class TopRole:
    """The bot's top role: above every role with a lower position."""

    position = 10

    def __gt__(self, role):
        return role.position < self.position


def perm_role(name, rid, *, managed=False, bot=False, position=1, **perms):
    r = fake_role(name, rid)
    r.permissions = discord.Permissions(**perms)
    r.managed = managed or bot
    r.position = position
    r.is_default.return_value = False
    r.is_bot_managed.return_value = bot
    r.edit = AsyncMock()
    return r


def forbidden():
    return discord.Forbidden(MagicMock(status=403), "Missing Permissions")


@pytest.fixture
def env():
    fans = perm_role("Fans", 1, send_messages=True, **EVENTS)
    high = perm_role("Event Host", 2, position=11, create_events=True)
    mod = perm_role("Moderator", 3, manage_messages=True, **EVENTS)
    admins = perm_role("Owners", 4, administrator=True, create_events=True)
    managers = perm_role("Managers", 5, manage_guild=True, **EVENTS)
    bot_role = perm_role("Vezina", 6, bot=True, position=10, **EVENTS)
    plain = perm_role("Plain", 7, send_messages=True)
    booster = perm_role("Server Booster", 8, managed=True, create_events=True)
    bettmens = perm_role("Bettmens", 9, **EVENTS)
    fan = fake_member(20, roles=[fans])
    staff = fake_member(21, roles=[mod])
    me = fake_member(99, bot=True, roles=[bot_role], top=TopRole())
    lounge = fake_category("Lounge")
    lounge.id = 50
    voice = fake_channel("voice-chat", lounge, discord.VoiceChannel, channel_id=51)
    guild = fake_guild(
        roles=[fans, high, mod, admins, managers, bot_role, plain, booster, bettmens],
        categories=[lounge],
        channels=[voice],
        members=[fan, staff, me],
    )
    everyone = guild.default_role
    everyone.id = 1000
    everyone.permissions = discord.Permissions(view_channel=True, create_events=True)
    everyone.managed = False
    everyone.position = 0
    everyone.is_default.return_value = True
    everyone.is_bot_managed.return_value = False
    everyone.edit = AsyncMock()
    guild.me = me
    bot = SimpleNamespace(config=Config(), journal=MagicMock(), get_cog=lambda name: None)
    return SimpleNamespace(**locals())


async def test_event_perms_taken_from_everyone_and_non_staff_roles(env):
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)

    for role in (env.everyone, env.fans, env.booster):
        perms = role.edit.await_args.kwargs["permissions"]
        assert not perms.create_events and not perms.manage_events
    assert env.everyone.edit.await_args.kwargs["permissions"].view_channel
    assert env.fans.edit.await_args.kwargs["permissions"].send_messages
    for role in (env.mod, env.admins, env.managers, env.bot_role, env.plain, env.high):
        role.edit.assert_not_awaited()
    env.bettmens.edit.assert_not_awaited()  # the configured admin role is staff
    assert line is not None
    first, note = line.split("\n")
    assert first == "Create/Manage Events taken from 3 roles (moderators only)"
    assert note == (
        "⚠️ Remove Create Events from @Event Host yourself (Server Settings → Roles; "
        "it sits above the bot's role): only moderators may add events."
    )
    kinds = [c.args[0] for c in env.bot.journal.write.call_args_list]
    assert kinds == ["events_lockdown"] * 3


async def test_a_booster_role_is_stripped_though_managed(env):
    taken, _ = await cog_mod.strip_roles(env.bot, env.guild, env.mod)
    assert taken[env.booster.id] == frozenset({"create_events"})
    env.bot_role.edit.assert_not_awaited()


async def test_a_role_edit_refused_by_discord_is_noted_with_its_error(env):
    env.fans.edit.side_effect = forbidden()
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    assert line is not None
    assert (
        "⚠️ Remove Create Events, Manage Events from @Fans yourself (Server Settings → "
        "Roles; Discord refused the bot: Missing Permissions)"
    ) in line


async def test_a_role_the_bot_holds_is_left_for_an_admin(env):
    env.me.roles.append(env.fans)
    env.bot_role.permissions = discord.Permissions()  # the bot's events come from @Fans
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    env.fans.edit.assert_not_awaited()
    assert line is not None
    assert f"@Fans yourself (Server Settings → Roles; {HELD_BY_BOT})" in line
    assert not line.endswith(cog_mod.BOT_NOTE)  # it keeps them through @Fans


async def test_overwrites_allowing_events_to_non_staff_are_neutralized(env):
    env.lounge.overwrites = {
        env.fans: discord.PermissionOverwrite(create_events=True, send_messages=True),
        env.mod: discord.PermissionOverwrite(create_events=True),
        env.bot_role: discord.PermissionOverwrite(manage_events=True),
        env.me: discord.PermissionOverwrite(manage_events=True),
        env.staff: discord.PermissionOverwrite(manage_events=True),
        env.fan: discord.PermissionOverwrite(manage_events=True, connect=False),
        env.booster: discord.PermissionOverwrite(create_events=True),
        env.bettmens: discord.PermissionOverwrite(create_events=True),
    }
    env.voice.overwrites = {env.plain: discord.PermissionOverwrite(speak=True)}

    line = await cog_mod.clear_overwrites(env.bot, env.guild, env.mod)

    assert line == (3, [])
    sent = env.lounge.edit.await_args.kwargs["overwrites"]
    assert sent[env.fans].create_events is None and sent[env.fans].send_messages is True
    assert sent[env.fan].manage_events is None and sent[env.fan].connect is False
    assert sent[env.booster].create_events is None
    for kept in (env.mod, env.bot_role, env.me, env.staff, env.bettmens):
        assert sent[kept] == env.lounge.overwrites[kept]
    env.voice.edit.assert_not_awaited()
    data = env.bot.journal.write.call_args.kwargs
    assert data["channel_id"] == 50 and data["target_ids"] == sorted([1, 8, 20])


async def test_an_overwrite_the_bot_cannot_edit_is_noted(env):
    env.voice.overwrites = {env.everyone: discord.PermissionOverwrite(create_events=True)}
    env.voice.edit.side_effect = discord.Forbidden(MagicMock(status=403), "Missing Access")
    count, notes = await cog_mod.clear_overwrites(env.bot, env.guild, env.mod)
    assert count == 0 and "#voice-chat (Missing Access)" in notes[0]


async def test_the_bot_needs_the_event_perms_itself(env):
    env.bot_role.permissions = discord.Permissions(create_events=True)
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    assert line is not None and line.endswith(cog_mod.BOT_NOTE)
    env.me.guild_permissions = discord.Permissions(administrator=True)
    for role in (env.fans, env.everyone, env.high, env.booster):
        role.permissions = discord.Permissions()
    assert await cog_mod.events_lockdown_step(env.bot, env.guild) is None


async def test_the_bot_losing_its_events_with_everyone_is_noted(env):
    env.bot_role.permissions = discord.Permissions(manage_events=True)
    # @everyone's Create Events was all the bot had: the cache still shows it
    assert cog_mod.bot_keeps_event_perms(env.guild, {})
    taken = {env.everyone.id: frozenset({"create_events"})}
    assert not cog_mod.bot_keeps_event_perms(env.guild, taken)
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    assert line is not None and line.endswith(cog_mod.BOT_NOTE)


def test_an_uncached_role_overwrite_is_mentioned_as_a_role():
    assert cog_mod.target_mention(discord.Object(5, type=discord.Role)) == "<@&5>"
    assert cog_mod.target_mention(discord.Object(5, type=discord.Member)) == "<@5>"


def test_step_runs_after_the_layout():
    assert (24, cog_mod.events_lockdown_step) in cog_mod.EventPerms.setup_steps
