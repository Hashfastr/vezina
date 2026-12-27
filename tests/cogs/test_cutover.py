from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import (
    fake_category,
    fake_channel,
    fake_guild,
    fake_interaction,
    fake_member,
    fake_role,
    invoke,
    invoke_checked,
)
from vezina import names
from vezina.cogs import cutover as cog_mod
from vezina.config import Config
from vezina.cutover import store
from vezina.services import guild as guild_service
from vezina.services.setup_lock import SETUP_RUNNING, setup_lock


def applied(channel):
    """edit() that changes the fake at once, as the gateway cache would."""

    async def edit(**kwargs):
        if "name" in kwargs:
            channel.name = kwargs["name"]
        if "category" in kwargs:
            channel.category = kwargs["category"]

    return edit


_cat_ids = iter(range(900, 999))


def new_category(name, **kwargs):
    category = fake_category(name)
    category.id = next(_cat_ids)
    category.channels = []
    return category


@pytest.fixture
async def env(db, monkeypatch):
    old = fake_category("Old")
    chat = fake_channel("chat", old, channel_id=1)
    general = fake_channel("hockey-general", old, channel_id=2)
    old.channels = [chat, general]

    async def delete(**_):  # Discord moves the children out; the cache shows None
        for ch in old.channels:
            if ch.category is old:
                ch.category = None

    old.delete = AsyncMock(side_effect=delete)
    for ch in (chat, general):
        ch.edit.side_effect = applied(ch)
    guild = fake_guild(categories=[old], channels=[chat, general])
    guild.create_category.side_effect = new_category
    bot: Any = SimpleNamespace(db=db, config=Config(), get_cog=lambda _: None)
    setup = AsyncMock(return_value="**Setup complete**")
    monkeypatch.setattr(cog_mod, "run_setup", setup)
    return SimpleNamespace(
        bot=bot, guild=guild, old=old, chat=chat, general=general, setup=setup, cog=None
    )


async def test_run_renames_in_place_and_hides_nothing(env):
    await store.set_mapping(env.bot.db, env.chat.id, "hockey-general")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)

    env.chat.edit.assert_awaited_once()
    assert env.chat.edit.await_args.kwargs["name"] == "hockey-general"
    # the old #hockey-general only gets out of the new one's way: same place, same permissions
    assert env.general.edit.await_args.kwargs == {
        "name": "old-hockey-general",
        "reason": cog_mod.REASON,
    }
    assert env.general.category is env.old
    env.guild.create_category.assert_not_awaited()  # no Legacy
    env.old.delete.assert_not_awaited()
    env.old.edit.assert_awaited_once_with(name="old-Old", reason=cog_mod.REASON)
    env.setup.assert_awaited_once()
    assert "Kept with history: 1" in lines
    assert "• #chat → #hockey-general" in lines  # what was mapped, for the admin who ran it
    assert "Renamed out of the way (left in place): 1" in lines
    assert await store.mapping(env.bot.db) == {}  # done: a rerun doesn't rename again


async def test_category_emptied_by_mapping_is_kept_and_renamed(env):
    await store.set_mapping(env.bot.db, env.chat.id, "hockey-general")
    await store.set_mapping(env.bot.db, env.general.id, "memes")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    env.old.delete.assert_not_awaited()
    env.old.edit.assert_awaited_once_with(name="old-Old", reason=cog_mod.REASON)
    assert "Old categories renamed to old-<name>: 1" in lines


async def test_failed_category_rename_is_reported(env):
    env.old.edit.side_effect = discord.Forbidden(MagicMock(status=403), "no access")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert any("category Old not renamed to old-Old" in line for line in lines)
    env.setup.assert_awaited_once()


async def test_unmapped_channels_are_left_alone(env):
    lounge = fake_channel("lounge", env.old, channel_id=3)
    env.old.channels.append(lounge)
    env.guild.channels.append(lounge)
    p = await cog_mod.current_plan(env.bot, env.guild)
    assert p.left_alone == 2 and [r.id for r in p.renamed] == [env.general.id]
    lines = await cog_mod.execute(env.bot, env.guild, p)
    lounge.edit.assert_not_awaited()
    env.chat.edit.assert_not_awaited()
    assert "Left as they are: 2" in lines


async def test_failed_rename_is_reported_and_keeps_the_category(env):
    env.general.edit.side_effect = discord.Forbidden(MagicMock(status=403), "no access")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert any("#hockey-general not renamed to #old-hockey-general" in line for line in lines)
    env.old.delete.assert_not_awaited()


async def test_stale_cache_skips_setup(env, monkeypatch):
    env.general.edit.side_effect = None  # Discord accepted it; the cache never shows it
    monkeypatch.setattr(guild_service.asyncio, "sleep", AsyncMock())
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert "run /setup in a minute" in lines[-1]
    env.setup.assert_not_awaited()


async def test_map_validates_kind_and_name(env):
    cog = cog_mod.Cutover(env.bot)
    i = fake_interaction(guild=env.guild)
    await invoke(cog.map_channel, cog, i, env.chat, "nope")
    assert "isn't a Vezina channel" in i.sent[-1][0]
    i = fake_interaction(guild=env.guild)
    await invoke(cog.map_channel, cog, i, env.chat, "vc-chat-1")
    assert "is a voice channel" in i.sent[-1][0]
    i = fake_interaction(guild=env.guild)
    await invoke(cog.map_channel, cog, i, env.chat, "#hockey-general")
    assert await store.mapping(env.bot.db) == {1: "hockey-general"}


async def test_run_without_confirm_only_shows_the_plan(env):
    cog = cog_mod.Cutover(env.bot)
    i = fake_interaction(guild=env.guild)
    await invoke(cog.run, cog, i, False)
    assert "confirm:True" in i.sent[-1][0]
    env.setup.assert_not_awaited()
    env.chat.edit.assert_not_awaited()


async def test_mapping_store_moves_a_target(db):
    await store.set_mapping(db, 1, "general")
    await store.set_mapping(db, 2, "general")
    await store.set_mapping(db, 2, "memes")
    await store.set_mapping(db, 3, "general")
    assert await store.mapping(db) == {2: "memes", 3: "general"}
    assert await store.remove_mapping(db, 3) and not await store.remove_mapping(db, 3)


def admin(guild, top_above=True):
    """An administrator whose top role is above (or not above) any role."""
    top = MagicMock()
    top.__gt__.return_value = top_above
    return fake_member(7, guild=guild, perms=discord.Permissions(administrator=True), top=top)


async def test_map_role_and_plan_show_the_team_role(env):
    cog = cog_mod.Cutover(env.bot)
    leafs = fake_role("Leafs", 11)
    env.guild.roles.append(leafs)
    env.guild.get_role = {11: leafs}.get
    user = admin(env.guild)
    i = fake_interaction(guild=env.guild, user=user)
    await invoke(cog.map_role, cog, i, leafs, "nope")
    assert "No NHL team" in i.sent[-1][0]
    i = fake_interaction(guild=env.guild, user=user)
    await invoke(cog.map_role, cog, i, leafs, "TOR")
    assert await store.team_role_mapping(env.bot.db) == {11: "TOR"}
    i = fake_interaction(guild=env.guild)
    await invoke(cog.show_plan, cog, i)
    assert "• @Leafs → @Toronto Maple Leafs" in i.sent[-1][0]
    i = fake_interaction(guild=env.guild)
    await invoke(cog.unmap_role, cog, i, leafs)
    assert await store.team_role_mapping(env.bot.db) == {}


async def test_map_role_refuses_privileged_roles(env):
    cog = cog_mod.Cutover(env.bot)
    mods = fake_role("Mods", 12)
    mods.permissions = discord.Permissions(manage_messages=True)
    i = fake_interaction(guild=env.guild, user=admin(env.guild))
    await invoke(cog.map_role, cog, i, mods, "TOR")
    assert "can't become a team role: it holds Manage Messages" in i.sent[-1][0]
    staff = fake_role("Moderator", 13)
    i = fake_interaction(guild=env.guild, user=admin(env.guild))
    await invoke(cog.map_role, cog, i, staff, "TOR")
    assert "staff or Vezina roles" in i.sent[-1][0]
    high = fake_role("Old VIP", 14)
    i = fake_interaction(guild=env.guild, user=admin(env.guild, top_above=False))
    await invoke(cog.map_role, cog, i, high, "TOR")
    assert "at or above your top role" in i.sent[-1][0]
    assert await store.team_role_mapping(env.bot.db) == {}


async def test_run_journals_and_logs_the_channel_mappings(env, monkeypatch):
    recorded = []
    monkeypatch.setattr(cog_mod, "record", lambda *a, **kw: recorded.append((a, kw)))
    await store.set_mapping(env.bot.db, env.chat.id, "hockey-general")
    p = await cog_mod.current_plan(env.bot, env.guild)
    await cog_mod.execute(env.bot, env.guild, p)
    [((_, kind, line), data)] = recorded
    assert kind == "cutover" and line.endswith("; kept: #chat → #hockey-general")
    assert data["kept"] == ["#chat → #hockey-general"] and data["adopted"] == [env.chat.id]


async def test_run_is_refused_while_setup_runs_and_the_other_way_round(env, monkeypatch):
    """/setup and /cutover run share one lock: overlapping runs would both
    create the missing roles, channels and guides."""
    from vezina.cogs import setup as setup_cog

    await store.set_mapping(env.bot.db, env.chat.id, "hockey-general")
    cog = cog_mod.Cutover(env.bot)
    async with setup_lock(env.bot):  # a /setup is running
        i = fake_interaction(guild=env.guild)
        await invoke(cog.run, cog, i, True)
        assert i.sent == [(SETUP_RUNNING, {"ephemeral": True})]
        env.chat.edit.assert_not_awaited()
        env.setup.assert_not_awaited()
        i = fake_interaction(guild=env.guild)
        await invoke(cog.run, cog, i, False)  # the plan is still shown
        assert "confirm:True" in i.sent[-1][0]
    monkeypatch.setattr(cog_mod, "reply_late", AsyncMock())
    i = fake_interaction(guild=env.guild)
    await invoke(cog.run, cog, i, True)  # free again
    env.setup.assert_awaited_once()
    assert await store.mapping(env.bot.db) == {}

    async def setup_while_cutover_runs(bot, guild):
        i = fake_interaction(guild=env.guild)
        await invoke(setup_cog.Setup.setup_command, setup_cog.Setup(env.bot, steps=[]), i)
        assert i.sent == [(SETUP_RUNNING, {"ephemeral": True})]
        return "**Setup complete**"

    env.setup.side_effect = setup_while_cutover_runs
    await invoke(cog.run, cog, fake_interaction(guild=env.guild), True)
    assert env.setup.await_count == 2


async def test_map_role_and_run_are_for_admins_only(env):
    cog = cog_mod.Cutover(env.bot)
    mod = fake_member(8, guild=env.guild, perms=discord.Permissions(manage_guild=True))
    # a mapped old channel (and its history) takes a Vezina channel's access on /cutover run
    i = fake_interaction(guild=env.guild, user=mod)
    assert not await invoke_checked(cog.map_channel, cog, i, env.chat, "hockey-general")
    assert i.sent[-1][0] == "Only administrators can do that."
    i = fake_interaction(guild=env.guild, user=mod)
    assert not await invoke_checked(cog.unmap, cog, i, env.chat)
    assert await store.mapping(env.bot.db) == {}
    i = fake_interaction(guild=env.guild, user=admin(env.guild))
    assert await invoke_checked(cog.map_channel, cog, i, env.chat, "hockey-general")
    assert await store.mapping(env.bot.db) == {env.chat.id: "hockey-general"}
    i = fake_interaction(guild=env.guild, user=mod)
    assert not await invoke_checked(cog.map_role, cog, i, fake_role("Leafs", 11), "TOR")
    assert i.sent[-1][0] == "Only administrators can do that."
    i = fake_interaction(guild=env.guild, user=mod)
    assert not await invoke_checked(cog.run, cog, i, True)
    env.setup.assert_not_awaited()
    i = fake_interaction(guild=env.guild, user=mod, client=env.bot)
    assert await invoke_checked(cog.show_plan, cog, i)  # planning stays with moderators


async def test_team_role_store_moves_a_team(db):
    await store.set_team_role(db, 1, "TOR")
    await store.set_team_role(db, 2, "TOR")
    await store.set_team_role(db, 2, "MTL")
    await store.set_team_role(db, 3, "TOR")
    assert await store.team_role_mapping(db) == {2: "MTL", 3: "TOR"}


async def test_setup_failure_keeps_the_cutover_report(env):
    env.setup.side_effect = RuntimeError("boom")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert "**Cutover done**" in lines
    assert "/setup failed part way (RuntimeError)" in lines[-1]


def perms(view=True, manage=True, roles=True):
    return SimpleNamespace(view_channel=view, manage_channels=manage, manage_roles=roles)


async def test_plan_warns_about_what_the_bot_cannot_touch(env):
    env.old.id = 50
    env.guild.me = MagicMock()
    hidden = fake_channel("hidden", env.old, channel_id=3)
    env.old.channels.append(hidden)
    env.guild.channels.append(hidden)
    env.chat.permissions_for = MagicMock(return_value=perms(roles=False))  # adopted: needs it
    env.general.permissions_for = MagicMock(return_value=perms(roles=False))  # renamed only
    hidden.permissions_for = MagicMock(return_value=perms(view=False))
    env.old.permissions_for = MagicMock(return_value=perms(manage=False))
    await store.set_mapping(env.bot.db, env.chat.id, "hockey-general")
    await store.set_mapping(env.bot.db, hidden.id, "welcome")
    leafs = fake_role("Leafs", 11)
    leafs.is_assignable.return_value = False
    env.guild.roles.append(leafs)
    env.guild.get_role = {11: leafs}.get
    await store.set_team_role(env.bot.db, 11, "TOR")
    cog = cog_mod.Cutover(env.bot)
    i = fake_interaction(guild=env.guild)
    await invoke(cog.show_plan, cog, i)
    text = i.sent[-1][0]
    assert "Bot can't see (1): #hidden." in text
    assert "Bot can't manage (2): #chat, category Old." in text
    assert "can't rename: @Leafs." in text
    assert text.rstrip().endswith("Then /setup builds the rest.")


async def test_old_channels_are_hidden_from_unverified_and_exiled(env):
    unverified, exiled = fake_role("Unverified", 1), fake_role("Exiled", 2)
    verified = fake_role("Hockey BlackJack", 3)
    env.guild.roles.extend([unverified, exiled, verified])
    keep = discord.PermissionOverwrite(send_messages=True)
    env.chat.overwrites = {verified: discord.PermissionOverwrite(view_channel=True)}
    env.general.overwrites = {unverified: keep}
    env.old.overwrites = {}
    loose = fake_channel("server-hub", None, channel_id=7)
    loose.overwrites = {unverified: discord.PermissionOverwrite(view_channel=False)}
    exiled_only = discord.PermissionOverwrite(view_channel=False)
    loose.overwrites[exiled] = exiled_only  # already hidden: left alone
    hockey = fake_category(names.HOCKEY)
    vezina_channel = fake_channel(names.MEMES, hockey, channel_id=8)
    env.guild.categories.append(hockey)
    env.guild.channels.extend([hockey, loose, vezina_channel])

    line = await cog_mod.hide_old_channels_step(env.bot, env.guild)
    assert line == "Old channels hidden from Unverified and Exiled: 3"  # Old, #chat, #general
    sent = env.general.edit.await_args.kwargs["overwrites"]
    assert sent[unverified].view_channel is False and sent[unverified].send_messages is True
    assert sent[exiled].view_channel is False
    assert env.chat.edit.await_args.kwargs["overwrites"][verified].view_channel is True
    env.old.edit.assert_awaited_once()
    loose.edit.assert_not_awaited()
    vezina_channel.edit.assert_not_awaited()
    hockey.edit.assert_not_awaited()


async def test_hiding_old_channels_reports_what_the_bot_cannot_edit(env):
    env.guild.roles.append(fake_role("Unverified", 1))
    env.chat.edit.side_effect = discord.Forbidden(MagicMock(status=403), "Missing Access")
    line = await cog_mod.hide_old_channels_step(env.bot, env.guild)
    assert line is not None and "⚠️ Couldn't hide" in line and "#chat (Missing Access)" in line


async def test_hiding_old_channels_needs_the_roles(env):
    assert await cog_mod.hide_old_channels_step(env.bot, env.guild) is None


def test_hide_step_runs_before_onboarding_lets_anyone_in():
    assert (19, cog_mod.hide_old_channels_step) in cog_mod.HideOldChannels.setup_steps


async def test_cutover_is_registered_only_with_setup_on_but_old_channels_are_always_hidden():
    from dataclasses import replace

    from discord.ext import commands

    from vezina.cogs.setup import collect_steps

    async def loaded(config: Config) -> Any:
        bot: Any = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        bot.config = config
        await cog_mod.setup(bot)
        return bot

    cfg = Config()
    assert cfg.bot.setup is False
    off = await loaded(cfg)
    assert "cutover" not in {c.name for c in off.tree.get_commands()}
    assert cog_mod.hide_old_channels_step in collect_steps(off)
    on = await loaded(replace(cfg, bot=replace(cfg.bot, setup=True)))
    assert "cutover" in {c.name for c in on.tree.get_commands()}
    assert collect_steps(on).count(cog_mod.hide_old_channels_step) == 1
