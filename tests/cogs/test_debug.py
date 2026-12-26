from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from tests.fakes import fake_guild, fake_interaction, fake_member, fake_role, invoke
from tests.test_privacy import rows_naming, seed_everything
from vezina.cogs import debug
from vezina.cogs.moderation import COG_NAME as MODERATION_COG
from vezina.cogs.moderation import Moderation
from vezina.config import Config
from vezina.exile import store as exile_store
from vezina.moderation.linkbans import LinkBans
from vezina.onboarding import store as profiles
from vezina.onboarding.flow import Profile

CFG = Config()
R = CFG.roles
DEBUG_CFG = replace(CFG, bot=replace(CFG.bot, debug=True))


async def loaded_commands(config: Config) -> set[str]:
    bot: Any = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    bot.config = config
    await debug.setup(bot)
    return {c.name for c in bot.tree.get_commands()}


async def test_debug_off_registers_no_command():
    assert CFG.bot.debug is False
    assert "debug" not in await loaded_commands(CFG)


async def test_debug_on_registers_wipe_user():
    assert "debug" in await loaded_commands(DEBUG_CFG)
    assert [c.name for c in debug.Debug.group.commands] == ["wipe-user"]


MANAGED = (R.minor, R.female, R.women_in_hockey, R.news, R.team_moderator, "Toronto Maple Leafs")


@pytest.fixture
async def env(db):
    roles = [fake_role(name, i) for i, name in enumerate((R.unverified, *MANAGED, "Booster"), 1)]
    guild = fake_guild(roles=roles)
    by_name = {r.name: r for r in roles}
    member = fake_member(42, guild=guild, roles=[by_name[n] for n in (*MANAGED, "Booster")])
    member.is_timed_out = MagicMock(return_value=True)
    moderator = fake_member(9, guild=guild, perms=discord.Permissions(manage_guild=True))
    guild.members = [member, moderator]
    guild.get_channel = MagicMock(return_value=None)  # mutes in channels since deleted
    journal = MagicMock()
    bot: Any = SimpleNamespace(
        db=db,
        config=DEBUG_CFG,
        journal=journal,
        get_cog=lambda _: None,
        fetch_user=AsyncMock(),
        link_bans=LinkBans(),
    )
    return SimpleNamespace(
        bot=bot, cog=debug.Debug(bot), guild=guild, member=member, moderator=moderator
    )


def user_of(member) -> Any:
    return SimpleNamespace(id=member.id, bot=False, mention=member.mention)


async def test_wipe_user_clears_the_database_resets_roles_and_logs(env):
    await seed_everything(env.bot.db, 42)
    await seed_everything(env.bot.db, 7)
    others = await rows_naming(env.bot.db, 7)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))

    # all that is left is the blank profile a join creates (cogs.onboarding.admit)
    # and the open nomination they made (someone else's election)
    assert await rows_naming(env.bot.db, 42) == {"user_profile": 1, "nominations": 1}
    assert await profiles.get_profile(env.bot.db, 42) == Profile(42)
    assert await rows_naming(env.bot.db, 7) == others
    # every role the bot manages is off, Unverified on, others kept
    assert {r.name for r in env.member.roles} == {R.unverified, "Booster"}
    env.member.timeout.assert_awaited_once()  # the quarantine's timeout ends
    reply = inter.sent[-1][0]
    assert "sent back to onboarding" in reply and "user_profile: 1" in reply
    assert "nominations: 1" in reply and "Couldn't undo" not in reply
    kind, data = env.bot.journal.write.call_args.args[0], env.bot.journal.write.call_args.kwargs
    assert kind == "debug_wipe" and data["user_id"] == 42 and data["by"] == 9
    assert "wiped <@42>" in data["line"] and data["tables"]["user_profile"] == 1


async def test_wipe_user_refreshes_the_exile_and_link_ban_caches(env):
    await seed_everything(env.bot.db, 42)
    await exile_store.load_cache(env.bot.db)
    await env.bot.link_bans.load(env.bot.db)
    assert exile_store.cached_is_exiled(env.bot.db, 42) is True
    assert [b.banned_by for b in env.bot.link_bans.list()] == [42]
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    # the interaction gate lets them through to onboarding again
    assert exile_store.cached_is_exiled(env.bot.db, 42) is False
    assert [b.banned_by for b in env.bot.link_bans.list()] == [None]
    assert [a.allowed_by for a in env.bot.link_bans.list_allowed()] == [None]


async def test_wipe_user_drops_their_queued_link_checks_first(env):
    order: list[str] = []
    moderation = MagicMock(spec=Moderation)

    async def drop(user_id: int) -> dict:
        order.append(f"drop {user_id}")
        return {}

    async def wipe(db, user_id: int) -> dict:
        order.append("wipe")
        return {}

    moderation.drop_link_checks = AsyncMock(side_effect=drop)
    env.bot.get_cog = MagicMock(return_value=moderation)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    with patch.object(debug, "wipe_user", side_effect=wipe):
        await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    env.bot.get_cog.assert_any_call(MODERATION_COG)
    assert order == ["drop 42", "wipe"]  # none written back after the wipe


async def test_wipe_user_of_someone_not_in_the_server(env):
    await seed_everything(env.bot.db, 500)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    ghost = SimpleNamespace(id=500, bot=False, mention="<@500>")
    await invoke(env.cog.wipe_user, env.cog, inter, ghost)
    assert await rows_naming(env.bot.db, 500) == {"nominations": 1}  # the open one they made
    assert await profiles.get_profile(env.bot.db, 500) is None
    assert "not in the server" in inter.sent[-1][0]


async def test_wipe_user_with_nothing_stored(env):
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    assert "held nothing" in inter.sent[-1][0]
    assert R.unverified in {r.name for r in env.member.roles}


async def test_wipe_user_refuses_bots(env):
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, SimpleNamespace(id=3, bot=True))
    assert "Bots" in inter.sent[-1][0]


def test_wipe_user_is_moderator_only():
    command = debug.Debug.group.get_command("wipe-user")
    assert isinstance(command, app_commands.Command) and command.checks
    assert debug.Debug.group.default_permissions == discord.Permissions(manage_guild=True)


def muted_channel(channel_id: int) -> Any:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.overwrites_for = MagicMock(
        return_value=discord.PermissionOverwrite(send_messages=False, add_reactions=False)
    )
    channel.set_permissions = AsyncMock()
    return channel


async def test_wipe_user_lifts_mute_overwrites_and_lists_failures(env):
    lifted, refused = muted_channel(5), muted_channel(6)
    refused.set_permissions.side_effect = discord.Forbidden(MagicMock(status=403), "Missing Access")
    env.guild.get_channel = MagicMock(side_effect={5: lifted, 6: refused}.get)
    for channel_id in (5, 6):
        await env.bot.db.execute(
            "INSERT INTO channel_mutes (channel_id, user_id, expires_at) VALUES (?, 42, ?)",
            (channel_id, "2099-01-01T00:00:00+00:00"),
        )
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    lifted.set_permissions.assert_awaited_once()
    assert lifted.set_permissions.await_args.args[0] is env.member
    reply = inter.sent[-1][0]
    assert "Couldn't undo in Discord" in reply and "/skrum mute in <#6>" in reply
    assert await rows_naming(env.bot.db, 42) == {"user_profile": 1}  # rows go regardless
