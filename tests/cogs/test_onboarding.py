from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina import names
from vezina.cogs import onboarding as ob
from vezina.config import Config
from vezina.onboarding import store
from vezina.onboarding.flow import Profile

CFG = Config()
R = CFG.roles


def fake_role(name):
    role = MagicMock(spec=discord.Role)
    role.name = name
    return role


def fake_text_channel(name):
    ch = MagicMock(spec=discord.TextChannel)
    ch.name = name
    ch.mention = f"<#{name}>"
    return ch


def fake_guild():
    guild = MagicMock(spec=discord.Guild)
    guild.name = "Hockey Hub"
    guild.roles = [
        fake_role(n)
        for n in (R.unverified, R.minor, R.male, R.female, R.unspecified, R.women_in_hockey)
    ] + [fake_role(R.news)]
    guild.text_channels = [fake_text_channel(n) for n in (names.WELCOME, names.TEAM_SELECT)]
    return guild


def fake_member(guild, user_id=42, bot=False):
    member = MagicMock(spec=discord.Member)
    member.id, member.bot, member.guild, member.roles = user_id, bot, guild, []
    member.add_roles = AsyncMock(side_effect=lambda *rs, **kw: member.roles.extend(rs))
    member.remove_roles = AsyncMock(
        side_effect=lambda *rs, **kw: [member.roles.remove(r) for r in rs]
    )
    member.edit = AsyncMock(
        side_effect=lambda roles, **kw: member.roles.__setitem__(slice(None), roles)
    )
    return member


def role_names(member):
    return {r.name for r in member.roles}


@pytest.fixture
def bot(db):
    return SimpleNamespace(db=db, config=CFG, add_view=MagicMock())


@pytest.fixture
def member():
    return fake_member(fake_guild())


def fake_interaction(bot, member) -> Any:  # duck-typed discord.Interaction
    response = SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock())
    return SimpleNamespace(client=bot, user=member, guild=member.guild, response=response)


async def profile_of(db, user_id) -> Profile:
    profile = await store.get_profile(db, user_id)
    assert profile is not None
    return profile


async def invoke(command: Any, cog, *args) -> None:
    """Run an app command's callback (the stubs bind Group subcommands without `self`)."""
    await command.callback(cog, *args)


def sent_text(interaction):
    return interaction.response.send_message.await_args.args[0]


def edited(interaction):
    return interaction.response.edit_message.await_args.kwargs


async def test_join_gives_unverified_and_creates_profile(bot, member):
    cog = ob.Onboarding(bot)
    await cog.on_member_join(member)
    assert role_names(member) == {R.unverified}
    assert await store.get_profile(bot.db, member.id) is not None


async def test_join_ignores_bots(bot, member):
    member.bot = True
    await ob.Onboarding(bot).on_member_join(member)
    member.add_roles.assert_not_awaited()
    assert await store.get_profile(bot.db, member.id) is None


async def test_full_flow_minor_female(bot, member):
    await ob.Onboarding(bot).on_member_join(member)
    start = fake_interaction(bot, member)
    await ob.handle_start(start)
    kwargs = start.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True and isinstance(kwargs["view"], ob.AgeView)

    age = fake_interaction(bot, member)
    await ob.handle_age(age, True)
    assert isinstance(edited(age)["view"], ob.GenderView)
    assert R.minor not in edited(age)["content"]

    gender = fake_interaction(bot, member)
    await ob.handle_gender(gender, "female")
    done = edited(gender)
    assert done["view"] is None
    assert "<#team-select>" in done["content"] and R.minor not in done["content"]
    assert role_names(member) == {R.minor, R.female}
    profile = await profile_of(bot.db, member.id)
    assert profile.is_minor is True and profile.gender == "female" and profile.onboarded_at


async def test_locked_gender_skips_step(bot, member):
    await store.set_gender(bot.db, member.id, "male")
    interaction = fake_interaction(bot, member)
    await ob.handle_age(interaction, False)
    content = edited(interaction)["content"]
    assert "/gender-request" in content and edited(interaction)["view"] is None
    assert role_names(member) == {R.male}
    assert (await profile_of(bot.db, member.id)).onboarded_at


async def test_stale_clicks_do_not_change_answers(bot, member):
    await ob.handle_age(fake_interaction(bot, member), False)
    await ob.handle_age(fake_interaction(bot, member), True)
    await ob.handle_gender(fake_interaction(bot, member), "male")
    await ob.handle_gender(fake_interaction(bot, member), "female")
    profile = await profile_of(bot.db, member.id)
    assert profile.is_minor is False and profile.gender == "male"
    assert R.minor not in role_names(member)


async def test_already_done_restores_roles_without_age(bot, member):
    await store.set_minor(bot.db, member.id, True)
    await store.set_gender(bot.db, member.id, "unspecified")
    await store.complete_onboarding(bot.db, member.id)
    member.roles.append(next(r for r in member.guild.roles if r.name == R.unverified))
    interaction = fake_interaction(bot, member)
    await ob.handle_start(interaction)
    text = sent_text(interaction)
    assert "already completed" in text and "Prefer not to say" in text
    assert "18" not in text and R.minor not in text
    assert role_names(member) == {R.minor, R.unspecified}


async def test_views_are_persistent(bot):
    cog = ob.Onboarding(bot)
    await cog.cog_load()
    views = [c.args[0] for c in bot.add_view.call_args_list]
    assert len(views) == 3
    for view in views:
        assert view.timeout is None and view.is_persistent()


async def test_onboarding_step_posts_then_refreshes(bot):
    guild = fake_guild()
    welcome = guild.text_channels[0]
    welcome.send = AsyncMock(return_value=SimpleNamespace(id=777))
    assert await ob.onboarding_step(bot, guild) == "Onboarding message posted."
    assert await bot.db.kv_get(ob.MESSAGE_KEY) == "777"
    assert isinstance(welcome.send.await_args_list[-1].kwargs["view"], ob.StartView)

    message = MagicMock(edit=AsyncMock())
    welcome.fetch_message = AsyncMock(return_value=message)
    assert await ob.onboarding_step(bot, guild) is None
    welcome.fetch_message.assert_awaited_once_with(777)
    message.edit.assert_not_awaited()  # unchanged since it was posted

    guild.name = "Renamed Hub"  # the embed changes: edited once
    assert await ob.onboarding_step(bot, guild) is None
    assert await ob.onboarding_step(bot, guild) is None
    message.edit.assert_awaited_once()


async def test_onboarding_step_reposts_when_message_deleted(bot):
    guild = fake_guild()
    welcome = guild.text_channels[0]
    await bot.db.kv_set(ob.MESSAGE_KEY, "5")
    welcome.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    welcome.send = AsyncMock(return_value=SimpleNamespace(id=6))
    assert await ob.onboarding_step(bot, guild) == "Onboarding message posted."
    assert await bot.db.kv_get(ob.MESSAGE_KEY) == "6"


async def test_onboarding_step_without_welcome_channel(bot):
    guild = fake_guild()
    guild.text_channels = []
    result = await ob.onboarding_step(bot, guild)
    assert result is not None and "not found" in result


def test_step_registered_once():
    assert (20, ob.onboarding_step) in ob.Onboarding.setup_steps


async def test_women_in_hockey_requires_female(bot, member):
    cog = ob.Onboarding(bot)
    await store.set_gender(bot.db, member.id, "male")
    interaction = fake_interaction(bot, member)
    await invoke(cog.wih_join, cog, interaction)
    assert "Sorry" in sent_text(interaction)
    member.add_roles.assert_not_awaited()


async def test_women_in_hockey_join_and_leave(bot, member):
    cog = ob.Onboarding(bot)
    await store.set_gender(bot.db, member.id, "female")
    await store.complete_onboarding(bot.db, member.id)
    await invoke(cog.wih_join, cog, fake_interaction(bot, member))
    assert role_names(member) == {R.women_in_hockey}
    await invoke(cog.wih_leave, cog, fake_interaction(bot, member))
    assert role_names(member) == set()


async def test_newsfeed_toggle(bot, member):
    cog = ob.Onboarding(bot)
    await store.complete_onboarding(bot.db, member.id)
    await invoke(cog.news_join, cog, fake_interaction(bot, member))
    assert role_names(member) == {R.news}
    await invoke(cog.news_leave, cog, fake_interaction(bot, member))
    assert role_names(member) == set()


async def test_toggle_missing_role_replies(bot, member):
    await store.complete_onboarding(bot.db, member.id)
    member.guild.roles = []
    interaction = fake_interaction(bot, member)
    cog = ob.Onboarding(bot)
    await invoke(cog.news_join, cog, interaction)
    assert "isn't set up" in sent_text(interaction)


def staff_perms(admin=False, manage=False):
    return SimpleNamespace(administrator=admin, manage_guild=manage)


async def test_gate_catches_members_who_skipped_onboarding(bot):
    guild = fake_guild()
    missed = fake_member(guild, 1)  # joined while offline: no profile, no Unverified
    done = fake_member(guild, 2)
    admin = fake_member(guild, 3)
    robot = fake_member(guild, 4, bot=True)
    pending = fake_member(guild, 5)
    pending.roles.append(next(r for r in guild.roles if r.name == R.unverified))
    for m in (missed, done, robot, pending):
        m.guild_permissions = staff_perms()
    admin.guild_permissions = staff_perms(admin=True)
    guild.members = [missed, done, admin, robot, pending]
    await store.complete_onboarding(bot.db, 2)

    assert await ob.gate_step(bot, guild) == "Members sent to onboarding: 1"
    assert role_names(missed) == {R.unverified}
    assert await store.get_profile(bot.db, 1) is not None
    for m in (done, admin, robot):
        assert role_names(m) == set()
    pending.add_roles.assert_not_awaited()
    assert await ob.gate_step(bot, guild) is None  # idempotent


async def test_gate_runs_on_ready(bot):
    guild = fake_guild()
    missed = fake_member(guild, 1)
    missed.guild_permissions = staff_perms()
    guild.members = [missed]
    bot.get_guild = lambda gid: guild
    await ob.Onboarding(bot).on_ready()
    assert role_names(missed) == {R.unverified}


def test_gate_step_registered():
    assert (21, ob.gate_step) in ob.Onboarding.setup_steps


async def test_self_service_roles_need_finished_onboarding(bot, member):
    cog = ob.Onboarding(bot)
    await store.set_gender(bot.db, member.id, "female")  # answered, never finished
    for command in (cog.news_join, cog.wih_join):
        inter = fake_interaction(bot, member)
        await invoke(command, cog, inter)
        assert sent_text(inter) == ob.NOT_ONBOARDED
    assert role_names(member) == set()


async def test_catch_up_restores_roles_of_members_who_rejoined_offline(bot):
    guild = fake_guild()
    minor = fake_member(guild, 1)  # rejoined while offline: no roles at all
    minor.guild_permissions = staff_perms()
    guild.members = [minor]
    await store.set_minor(bot.db, 1, True)
    await store.set_gender(bot.db, 1, "female")
    await store.complete_onboarding(bot.db, 1)
    bot.get_guild = lambda gid: guild
    await ob.Onboarding(bot).on_ready()
    assert role_names(minor) == {R.minor, R.female}
    assert await ob.gate_step(bot, guild) is None  # nothing left to do


async def test_gate_strips_access_roles_from_members_in_onboarding(bot):
    guild = fake_guild()
    tor = fake_role("Toronto Maple Leafs")
    guild.roles.append(tor)
    news = next(r for r in guild.roles if r.name == R.news)
    unverified = next(r for r in guild.roles if r.name == R.unverified)
    pending = fake_member(guild, 1)
    pending.roles.extend([unverified, tor, news])
    pending.guild_permissions = staff_perms()
    guild.members = [pending]
    await ob.gate_step(bot, guild)
    assert role_names(pending) == {R.unverified}
