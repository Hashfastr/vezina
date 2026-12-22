from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests import fakes
from tests.fakes import fake_channel, fake_guild, fake_member, fake_role, invoke, role_names
from vezina import names
from vezina.cogs import onboarding as ob
from vezina.config import Config
from vezina.onboarding import store
from vezina.onboarding.flow import Profile

CFG = Config()
R = CFG.roles


HUB_ROLES = (R.unverified, R.minor, R.male, R.female, R.unspecified, R.women_in_hockey, R.news)


def hub_guild():
    return fake_guild(
        roles=[fake_role(n) for n in HUB_ROLES],
        channels=[fake_channel(n) for n in (names.WELCOME, names.TEAM_SELECT)],
    )


@pytest.fixture
async def bot(db):
    """A bot past its first gate: members from before it were already let in."""
    await db.kv_set(ob.GRANDFATHERED_KEY, "2026-01-01T00:00:00+00:00")
    return SimpleNamespace(db=db, config=CFG, add_view=MagicMock())


@pytest.fixture
async def new_bot(bot):
    """A bot that has never gated anyone: everyone present is an existing member."""
    await bot.db.kv_delete(ob.GRANDFATHERED_KEY)
    return bot


@pytest.fixture
def member():
    return fake_member(guild=hub_guild())


def fake_interaction(bot, member) -> Any:  # duck-typed discord.Interaction
    return fakes.fake_interaction(client=bot, user=member, guild=member.guild)


async def profile_of(db, user_id) -> Profile:
    profile = await store.get_profile(db, user_id)
    assert profile is not None
    return profile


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
    await store.claim_minor(bot.db, member.id, True)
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
    guild = hub_guild()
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
    guild = hub_guild()
    welcome = guild.text_channels[0]
    await bot.db.kv_set(ob.MESSAGE_KEY, "5")
    welcome.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    welcome.send = AsyncMock(return_value=SimpleNamespace(id=6))
    assert await ob.onboarding_step(bot, guild) == "Onboarding message posted."
    assert await bot.db.kv_get(ob.MESSAGE_KEY) == "6"


async def test_onboarding_step_without_welcome_channel(bot):
    guild = hub_guild()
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
    guild = hub_guild()
    missed = fake_member(1, guild=guild)  # joined while offline: no profile, no Unverified
    done = fake_member(2, guild=guild)
    admin = fake_member(3, guild=guild)
    robot = fake_member(4, guild=guild, bot=True)
    pending = fake_member(5, guild=guild)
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
    guild = hub_guild()
    missed = fake_member(1, guild=guild)
    missed.guild_permissions = staff_perms()
    guild.members = [missed]
    bot.guilds = [guild]  # guild_id 0 (CFG's default): the first guild joined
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
    guild = hub_guild()
    minor = fake_member(1, guild=guild)  # rejoined while offline: no roles at all
    minor.guild_permissions = staff_perms()
    guild.members = [minor]
    await store.claim_minor(bot.db, 1, True)
    await store.set_gender(bot.db, 1, "female")
    await store.complete_onboarding(bot.db, 1)
    bot.guilds = [guild]  # guild_id 0 (CFG's default): the first guild joined
    await ob.Onboarding(bot).on_ready()
    assert role_names(minor) == {R.minor, R.female}
    assert await ob.gate_step(bot, guild) is None  # nothing left to do


async def test_gate_strips_access_roles_from_members_in_onboarding(bot):
    guild = hub_guild()
    tor = fake_role("Toronto Maple Leafs")
    guild.roles.append(tor)
    news = next(r for r in guild.roles if r.name == R.news)
    unverified = next(r for r in guild.roles if r.name == R.unverified)
    pending = fake_member(1, guild=guild)
    pending.roles.extend([unverified, tor, news])
    pending.guild_permissions = staff_perms()
    guild.members = [pending]
    await ob.gate_step(bot, guild)
    assert role_names(pending) == {R.unverified}


def forbidden():
    return discord.Forbidden(MagicMock(status=403), "Missing Permissions")


async def test_completion_changes_roles_in_one_request(bot, member):
    await ob.Onboarding(bot).on_member_join(member)
    await ob.handle_age(fake_interaction(bot, member), False)
    member.add_roles.reset_mock()
    await ob.handle_gender(fake_interaction(bot, member), "male")
    # the gender role and dropping Unverified together, not one call each
    member.edit.assert_awaited_once()
    member.add_roles.assert_not_awaited()
    assert role_names(member) == {R.male}


async def test_role_failure_is_answered_and_the_next_click_resumes(bot, member):
    await ob.Onboarding(bot).on_member_join(member)
    await ob.handle_age(fake_interaction(bot, member), True)
    member.edit.side_effect = forbidden()
    failed = fake_interaction(bot, member)
    await ob.handle_gender(failed, "female")
    assert sent_text(failed) == ob.ROLE_ERROR
    assert failed.response.send_message.await_args.kwargs["ephemeral"] is True
    failed.response.edit_message.assert_not_awaited()  # the flow message keeps its buttons
    assert role_names(member) == {R.unverified, R.minor}
    assert (await profile_of(bot.db, member.id)).onboarded_at is None  # not done yet

    member.edit.side_effect = lambda roles, **kw: member.roles.__setitem__(slice(None), roles)
    retry = fake_interaction(bot, member)
    await ob.handle_gender(retry, "male")  # a stale button: the stored answer stands
    assert edited(retry)["view"] is None and "all set" in edited(retry)["content"]
    assert role_names(member) == {R.minor, R.female}
    assert (await profile_of(bot.db, member.id)).onboarded_at


async def test_age_role_failure_still_moves_on(bot, member):
    member.add_roles.side_effect = forbidden()
    interaction = fake_interaction(bot, member)
    await ob.handle_age(interaction, True)
    assert isinstance(edited(interaction)["view"], ob.GenderView)
    assert (await profile_of(bot.db, member.id)).is_minor is True


async def test_double_click_on_gender_keeps_one_answer(bot, member):
    import asyncio

    await ob.handle_age(fake_interaction(bot, member), False)
    clicks = [fake_interaction(bot, member) for _ in range(2)]
    await asyncio.gather(ob.handle_gender(clicks[0], "male"), ob.handle_gender(clicks[1], "female"))
    assert (await profile_of(bot.db, member.id)).gender == "male"
    assert role_names(member) == {R.male}
    assert all(edited(c)["view"] is None for c in clicks)


async def test_leaving_mid_flow_and_rejoining_resumes_at_gender(bot):
    guild = hub_guild()
    first = fake_member(guild=guild)
    cog = ob.Onboarding(bot)
    await cog.on_member_join(first)
    await ob.handle_age(fake_interaction(bot, first), True)
    back = fake_member(guild=guild)  # rejoined: Discord dropped every role
    await cog.on_member_join(back)
    assert role_names(back) == {R.unverified}
    start = fake_interaction(bot, back)
    await ob.handle_start(start)
    assert isinstance(start.response.send_message.await_args.kwargs["view"], ob.GenderView)
    await ob.handle_age(fake_interaction(bot, back), False)  # can't reset the age answer
    await ob.handle_gender(fake_interaction(bot, back), "unspecified")
    assert role_names(back) == {R.minor, R.unspecified}


async def test_toggle_role_failure_is_answered(bot, member):
    await store.complete_onboarding(bot.db, member.id)
    member.add_roles.side_effect = forbidden()
    interaction = fake_interaction(bot, member)
    cog = ob.Onboarding(bot)
    await invoke(cog.news_join, cog, interaction)
    assert "couldn't be changed" in sent_text(interaction)
    assert interaction.response.send_message.await_count == 1


TOR = "Toronto Maple Leafs"


async def finished_profile(db, user_id, *, minor=True, gender="female", team: str | None = "TOR"):
    from vezina.roles.selector import set_user_team

    await store.claim_minor(db, user_id, minor)
    await store.set_gender(db, user_id, gender)
    if team is not None:
        await set_user_team(db, user_id, team)
    await store.complete_onboarding(db, user_id)


def rejoined(guild):
    return fake_member(guild=guild)  # Discord dropped every role


async def test_online_rejoin_restores_completion_roles(bot, caplog):
    guild = hub_guild()
    guild.roles.append(fake_role(TOR))
    await finished_profile(bot.db, 42)
    back = rejoined(guild)
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.minor, R.female, TOR}  # no Unverified, no "Get started"
    back.edit.assert_awaited_once()  # one request, like restore_onboarded
    assert R.minor not in caplog.text
    guild.members = [back]
    assert await ob.gate_step(bot, guild) is None  # startup catch-up agrees: nothing to do


async def test_restore_keeps_a_minor_role_a_moderator_added(bot):
    # vezina-efb.142: an adult profile must not strip a hand-added minor role,
    # neither on startup/reconnect (on_ready) nor by clicking "Get started" again
    guild = hub_guild()
    await finished_profile(bot.db, 42, minor=False, gender="male", team=None)
    adult = fake_member(guild=guild, roles=[r for r in guild.roles if r.name in (R.minor, R.male)])
    guild.members = [adult]
    bot.guilds = [guild]
    await ob.Onboarding(bot).on_ready()
    assert role_names(adult) == {R.minor, R.male}
    await ob.handle_start(fake_interaction(bot, adult))
    assert role_names(adult) == {R.minor, R.male}


async def test_online_rejoin_of_adult_without_team(bot):
    guild = hub_guild()
    await finished_profile(bot.db, 42, minor=False, gender="male", team=None)
    back = rejoined(guild)
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.male}


async def test_rejoin_mid_flow_still_gets_unverified(bot):
    await store.claim_minor(bot.db, 42, False)  # answered age, never finished
    back = rejoined(hub_guild())
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.unverified}


async def test_rejoin_after_purge_onboards_afresh(bot):
    from datetime import UTC, datetime, timedelta

    from vezina import privacy

    await finished_profile(bot.db, 42, team=None)
    await privacy.mark_left(bot.db, 42)
    assert await privacy.purge_departed(bot.db, datetime.now(UTC) + timedelta(days=1)) == 1
    back = rejoined(hub_guild())
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.unverified}
    profile = await profile_of(bot.db, 42)
    assert profile.is_minor is None and profile.onboarded_at is None
    start = fake_interaction(bot, back)
    await ob.handle_start(start)
    assert isinstance(start.response.send_message.await_args.kwargs["view"], ob.AgeView)


async def test_rejoin_restore_failure_falls_back_to_onboarding(bot, caplog):
    guild = hub_guild()
    await finished_profile(bot.db, 42, team=None)
    back = rejoined(guild)
    back.edit.side_effect = forbidden()  # the multi-role restore fails
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.unverified}
    assert "could not restore" in caplog.text and R.minor not in caplog.text

    back.edit.side_effect = lambda roles, **kw: back.roles.__setitem__(slice(None), roles)
    start = fake_interaction(bot, back)  # not stuck: "Get started" restores the roles
    await ob.handle_start(start)
    assert "already completed" in sent_text(start)
    assert role_names(back) == {R.minor, R.female}


async def test_join_role_failure_is_logged_not_raised(bot, member, caplog):
    member.add_roles.side_effect = forbidden()
    await ob.Onboarding(bot).on_member_join(member)
    assert "could not send" in caplog.text
    assert await store.get_profile(bot.db, member.id) is not None  # gated on next startup


async def test_rejoin_when_both_role_changes_fail(bot, caplog):
    await finished_profile(bot.db, 42, team=None)
    back = rejoined(hub_guild())
    back.edit.side_effect = forbidden()
    back.add_roles.side_effect = forbidden()
    await ob.Onboarding(bot).on_member_join(back)  # does not raise
    assert role_names(back) == set()
    assert R.minor not in caplog.text


# --- members from before the bot ---------------------------------------------


async def test_existing_members_are_let_in_once_instead_of_gated(new_bot):
    bot = new_bot
    guild = hub_guild()
    tor, mtl = fake_role("Toronto Maple Leafs"), fake_role("Montréal Canadiens")
    old = fake_role("Leafs Nation")  # not a Vezina team role: they pick a team later
    guild.roles.extend([tor, mtl, old])
    fan = fake_member(1, guild=guild, roles=[tor])
    two = fake_member(2, guild=guild, roles=[mtl, tor])  # highest listed last
    teamless = fake_member(3, guild=guild, roles=[old])
    robot = fake_member(4, guild=guild, bot=True)
    pending = fake_member(5, guild=guild)  # joined after the bot: in the flow
    pending.roles.append(next(r for r in guild.roles if r.name == R.unverified))
    guild.members = [fan, two, teamless, robot, pending]
    for m in guild.members:
        m.guild_permissions = staff_perms()

    line = await ob.gate_step(bot, guild)
    assert line is not None and "Existing members let in without onboarding: 3" in line
    assert (await profile_of(bot.db, 1)).team == "TOR"
    assert (await profile_of(bot.db, 2)).team == "TOR"
    third = await profile_of(bot.db, 3)
    assert (third.team, third.is_minor, third.gender) == (None, False, "unspecified")
    assert third.onboarded_at is not None
    assert role_names(fan) == {"Toronto Maple Leafs", R.unspecified}
    assert role_names(teamless) == {"Leafs Nation", R.unspecified}
    assert await store.get_profile(bot.db, 4) is None
    assert await store.get_profile(bot.db, 5) is None
    assert role_names(pending) == {R.unverified}

    late = fake_member(6, guild=guild)  # joined while offline, after the first run
    late.guild_permissions = staff_perms()
    guild.members.append(late)
    assert await ob.gate_step(bot, guild) == "Members sent to onboarding: 1"
    assert role_names(late) == {R.unverified}


async def test_existing_members_keep_answers_already_given(new_bot):
    guild = hub_guild()
    minor = fake_member(1, guild=guild)
    minor.guild_permissions = staff_perms()
    guild.members = [minor]
    await store.claim_minor(new_bot.db, 1, True)
    await ob.gate_step(new_bot, guild)
    profile = await profile_of(new_bot.db, 1)
    assert (profile.is_minor, profile.gender) == (True, "unspecified")
    assert R.minor in role_names(minor)


async def test_nobody_is_gated_before_existing_members_are_known(new_bot):
    guild = hub_guild()  # started before the first /setup: wait for it
    member = fake_member(1, guild=guild)
    member.guild_permissions = staff_perms()
    guild.members = [member]
    new_bot.guilds = [guild]
    await ob.Onboarding(new_bot).on_ready()
    assert role_names(member) == set()
    assert await store.get_profile(new_bot.db, 1) is None

    guild = fake_guild(roles=[fake_role(R.minor)])  # no Unverified (its creation failed)
    member.guild = guild
    guild.members = [member]
    assert await ob.gate_step(new_bot, guild) is None
    assert await store.get_profile(new_bot.db, 1) is None
    assert await new_bot.db.kv_get(ob.GRANDFATHERED_KEY) is None

    guild = hub_guild()
    guild.chunked = False  # member list still loading
    guild.members = [member]
    assert await ob.gate_step(new_bot, guild) is None
    assert role_names(member) == set()
    assert await new_bot.db.kv_get(ob.GRANDFATHERED_KEY) is None
