from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests import fakes
from tests.fakes import (
    fake_category,
    fake_channel,
    fake_guild,
    fake_member,
    fake_role,
    forbidden,
    invoke,
    role_names,
    stale_cache,
)
from vezina import names
from vezina.cogs import onboarding as ob
from vezina.config import Config
from vezina.onboarding import gate, store
from vezina.onboarding.flow import Profile

CFG = Config()
R = CFG.roles


HAND_GIVEN = "Women in Hockey"  # a server role the bot doesn't manage, given by hand
HUB_ROLES = (
    R.unverified,
    R.minor,
    R.male,
    R.female,
    R.unspecified,
    R.news,
    R.swear_jar,
    HAND_GIVEN,
)


def team_role(name, permissions=None):
    """A team role as /setup leaves it: no permissions of its own."""
    role = fake_role(name)
    role.permissions = permissions or discord.Permissions.none()
    return role


def hub_guild():
    return fake_guild(
        roles=[fake_role(n) for n in HUB_ROLES],
        channels=[fake_channel(n) for n in (names.WELCOME, names.TEAM_SELECT)],
    )


@pytest.fixture
async def bot(db):
    """A bot past its first gate: members from before it were already let in."""
    await db.kv_set(ob.GRANDFATHERED_KEY, "2026-01-01T00:00:00+00:00")
    return SimpleNamespace(db=db, config=CFG, add_view=MagicMock(), add_dynamic_items=MagicMock())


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


# --- Discord's own gates first (gate.awaiting_discord: Member.pending) -------------
# A role exempts a member from the server's verification level (phone, account
# age) and completes a pending member's rules screening: no role until both pass.


def pending_member(uid: int = 42, guild=None) -> Any:
    m = fake_member(uid, guild=guild or hub_guild())
    m.pending = True  # joined, rules screening not yet accepted
    return m


def cleared(m: Any) -> tuple[Any, Any]:
    """(before, after) of the member update Discord sends when they pass screening."""
    before = SimpleNamespace(**{k: getattr(m, k) for k in ("id", "bot", "roles")}, pending=True)
    m.pending = False
    return before, m


async def test_join_while_pending_gives_no_role_until_discord_clears(bot):
    joiner = pending_member()
    cog = ob.Onboarding(bot)
    await cog.on_member_join(joiner)
    assert role_names(joiner) == set()  # no role: Discord's screening and verification apply
    joiner.add_roles.assert_not_awaited()
    joiner.edit.assert_not_awaited()
    await cog.on_member_update(*cleared(joiner))
    assert role_names(joiner) == {R.unverified}  # then the usual flow: #welcome, Get started
    assert await store.get_profile(bot.db, joiner.id) is not None


async def test_a_pending_rejoin_gets_its_roles_back_only_once_cleared(bot):
    guild = hub_guild()
    guild.roles.append(team_role(TOR))
    await finished_profile(bot.db, 42)
    back = pending_member(guild=guild)
    guild.members = [back]
    cog = ob.Onboarding(bot)
    await cog.on_member_join(back)
    assert await ob.restore_onboarded(bot, guild) == 0  # the startup catch-up waits too
    assert role_names(back) == set()
    await cog.on_member_update(*cleared(back))
    assert role_names(back) == {R.minor, R.female, TOR}


async def test_an_update_without_screening_change_admits_no_one(bot, member):
    before: Any = SimpleNamespace(id=member.id, bot=False, roles=list(member.roles), pending=False)
    await ob.Onboarding(bot).on_member_update(before, member)
    member.add_roles.assert_not_awaited()
    member.edit.assert_not_awaited()


async def test_sweeps_skip_members_discord_still_holds(bot, new_bot):
    guild = hub_guild()
    waiting = pending_member(1, guild)
    waiting.guild_permissions = staff_perms()
    guild.members = [waiting]
    assert await ob.gate_unonboarded(bot, guild) == 0  # no Unverified while pending
    assert role_names(waiting) == set()
    guild.chunked = True
    await ob.grandfather_existing(new_bot, guild, setup=True)
    assert 1 not in await store.onboarded_profiles(bot.db)  # not let in without the rules


async def test_a_retry_stops_once_the_member_is_pending(bot):
    guild = hub_guild()
    joiner = pending_member(guild=guild)
    guild.members = [joiner]
    assert await gate.still_ungated(bot, joiner) is False
    joiner.pending = False
    assert await gate.still_ungated(bot, joiner) is True


async def test_join_ignores_bots(bot, member):
    member.bot = True
    await ob.Onboarding(bot).on_member_join(member)
    member.add_roles.assert_not_awaited()
    assert await store.get_profile(bot.db, member.id) is None


async def test_get_started_finishes_as_an_adult_of_unspecified_gender(bot, member):
    await ob.Onboarding(bot).on_member_join(member)
    start = fake_interaction(bot, member)
    await ob.handle_start(start)
    text = sent_text(start)
    assert start.response.send_message.await_args.kwargs == {"ephemeral": True}  # no view
    assert "all set" in text and "<#team-select>" in text and "ask a moderator" in text
    assert "Not specified" in text and "18" not in text and R.minor not in text
    assert role_names(member) == {R.unspecified}
    profile = await profile_of(bot.db, member.id)
    assert profile.is_minor is False and profile.gender == "unspecified" and profile.onboarded_at


async def test_get_started_keeps_answers_already_stored(bot, member):
    """A minor role a moderator added mid-onboarding, and an earlier member's
    answers (e.g. the old questions, answered before a rejoin), stand."""
    await ob.Onboarding(bot).on_member_join(member)
    await store.mark_minor(bot.db, member.id)
    await store.set_gender(bot.db, member.id, "female")
    await ob.handle_start(fake_interaction(bot, member))
    assert role_names(member) == {R.minor, R.female}
    profile = await profile_of(bot.db, member.id)
    assert profile.is_minor is True and profile.gender == "female" and profile.onboarded_at


async def test_get_started_twice_keeps_one_finish(bot, member):
    await ob.handle_start(fake_interaction(bot, member))
    first = (await profile_of(bot.db, member.id)).onboarded_at
    again = fake_interaction(bot, member)
    await ob.handle_start(again)
    assert "already completed" in sent_text(again)
    assert (await profile_of(bot.db, member.id)).onboarded_at == first


async def test_already_done_restores_roles_without_age(bot, member):
    await store.mark_minor(bot.db, member.id)
    await store.set_gender(bot.db, member.id, "unspecified")
    await store.complete_onboarding(bot.db, member.id)
    member.roles.append(next(r for r in member.guild.roles if r.name == R.unverified))
    interaction = fake_interaction(bot, member)
    await ob.handle_start(interaction)
    text = sent_text(interaction)
    assert "already completed" in text and "Not specified" in text
    assert "18" not in text and R.minor not in text
    assert role_names(member) == {R.minor, R.unspecified}


async def test_views_are_persistent(bot, monkeypatch):
    cog = ob.Onboarding(bot)
    monkeypatch.setattr(cog.sweep, "start", lambda: None)
    await cog.cog_load()
    (view,) = [c.args[0] for c in bot.add_view.call_args_list]
    assert isinstance(view, ob.StartView)
    assert view.timeout is None and view.is_persistent()
    bot.add_dynamic_items.assert_called_once_with(
        ob.RetiredQuestionButton, ob.RetiredGenderRequestButton
    )
    bot.remove_dynamic_items = MagicMock()
    await cog.cog_unload()  # as moderation's and teammods' do
    bot.remove_dynamic_items.assert_called_once_with(
        ob.RetiredQuestionButton, ob.RetiredGenderRequestButton
    )


@pytest.mark.parametrize(
    "custom_id",
    [
        "onboarding:age:minor",
        "onboarding:age:adult",
        "onboarding:gender:male",
        "onboarding:gender:female",
        "onboarding:gender:unspecified",
    ],
)
async def test_an_old_age_or_gender_button_is_answered_without_storing(bot, member, custom_id):
    await ob.Onboarding(bot).on_member_join(member)
    template = ob.RetiredQuestionButton.__discord_ui_compiled_template__
    match = template.fullmatch(custom_id)
    assert match is not None
    click = fake_interaction(bot, member)
    item = await ob.RetiredQuestionButton.from_custom_id(click, MagicMock(), match)
    await item.callback(click)
    edit = edited(click)
    assert edit["view"] is None and "Get started" in edit["content"]
    assert await profile_of(bot.db, member.id) == Profile(member.id)  # nothing stored
    assert role_names(member) == {R.unverified}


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


async def test_onboarding_step_skips_archived_namesakes(bot):
    """After archiving and /setup, the message goes to the live #welcome and
    links the live #rules, never their mods-only copies in Archive."""
    guild = hub_guild()
    archive = fake_category(names.ARCHIVE)
    old_welcome = fake_channel(names.WELCOME, archive, channel_id=90)
    old_rules = fake_channel(names.RULES, archive, channel_id=91)
    welcome = guild.text_channels[0]
    welcome.send = AsyncMock(return_value=SimpleNamespace(id=777))
    guild.text_channels[:0] = [old_welcome, old_rules]  # first: a name-only lookup's pick
    guild.text_channels.append(fake_channel(names.RULES, channel_id=3))
    assert await ob.onboarding_step(bot, guild) == "Onboarding message posted."
    old_welcome.send.assert_not_awaited()
    embed = welcome.send.await_args_list[-1].kwargs["embed"]
    assert "Please read <#3> first" in embed.description


async def test_onboarding_step_without_welcome_channel(bot):
    guild = hub_guild()
    guild.text_channels = []
    result = await ob.onboarding_step(bot, guild)
    assert result is not None and "not found" in result


def test_step_registered_once():
    assert (20, ob.onboarding_step) in ob.Onboarding.setup_steps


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
    inter = fake_interaction(bot, member)
    await invoke(cog.news_join, cog, inter)
    assert sent_text(inter) == ob.NOT_ONBOARDED
    assert role_names(member) == set()


async def test_catch_up_restores_roles_of_members_who_rejoined_offline(bot):
    guild = hub_guild()
    minor = fake_member(1, guild=guild)  # rejoined while offline: no roles at all
    minor.guild_permissions = staff_perms()
    guild.members = [minor]
    await store.mark_minor(bot.db, 1)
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
    swear_jar = next(r for r in guild.roles if r.name == R.swear_jar)
    unverified = next(r for r in guild.roles if r.name == R.unverified)
    pending = fake_member(1, guild=guild)
    pending.roles.extend([unverified, tor, news, swear_jar])
    pending.guild_permissions = staff_perms()
    guild.members = [pending]
    await ob.gate_step(bot, guild)
    assert role_names(pending) == {R.unverified}


async def test_completion_changes_roles_in_one_request(bot, member):
    await ob.Onboarding(bot).on_member_join(member)
    member.add_roles.reset_mock()
    await ob.handle_start(fake_interaction(bot, member))
    # the gender role and dropping Unverified together, not one call each
    member.edit.assert_awaited_once()
    member.add_roles.assert_not_awaited()
    assert role_names(member) == {R.unspecified}


async def test_role_failure_is_answered_and_the_next_click_resumes(bot, member):
    await ob.Onboarding(bot).on_member_join(member)
    member.edit.side_effect = forbidden()
    failed = fake_interaction(bot, member)
    await ob.handle_start(failed)
    assert sent_text(failed) == ob.ROLE_ERROR
    assert failed.response.send_message.await_args.kwargs["ephemeral"] is True
    assert role_names(member) == {R.unverified}
    assert (await profile_of(bot.db, member.id)).onboarded_at is None  # not done yet

    member.edit.side_effect = lambda roles, **kw: member.roles.__setitem__(slice(None), roles)
    retry = fake_interaction(bot, member)
    await ob.handle_start(retry)
    assert "all set" in sent_text(retry)
    assert role_names(member) == {R.unspecified}
    assert (await profile_of(bot.db, member.id)).onboarded_at


async def test_double_click_on_get_started_finishes_once(bot, member):
    import asyncio

    await ob.Onboarding(bot).on_member_join(member)
    clicks = [fake_interaction(bot, member) for _ in range(2)]
    await asyncio.gather(*(ob.handle_start(c) for c in clicks))
    assert role_names(member) == {R.unspecified}
    assert all(c.response.send_message.await_count == 1 for c in clicks)
    assert (await profile_of(bot.db, member.id)).onboarded_at


async def test_leaving_mid_flow_and_rejoining_keeps_the_stored_answers(bot):
    guild = hub_guild()
    first = fake_member(guild=guild)
    cog = ob.Onboarding(bot)
    await cog.on_member_join(first)
    await store.mark_minor(bot.db, first.id)  # a moderator added the minor role
    back = fake_member(guild=guild)  # rejoined: Discord dropped every role
    await cog.on_member_join(back)
    assert role_names(back) == {R.unverified}
    await ob.handle_start(fake_interaction(bot, back))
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

    if minor:
        await store.mark_minor(db, user_id)
    await store.set_gender(db, user_id, gender)
    await store.assume_defaults(db, user_id)
    if team is not None:
        await set_user_team(db, user_id, team)
    await store.complete_onboarding(db, user_id)


def rejoined(guild):
    return fake_member(guild=guild)  # Discord dropped every role


async def test_online_rejoin_restores_completion_roles(bot, caplog):
    guild = hub_guild()
    guild.roles.append(team_role(TOR))
    await finished_profile(bot.db, 42)
    back = rejoined(guild)
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.minor, R.female, TOR}  # no Unverified, no "Get started"
    back.edit.assert_awaited_once()  # one request, like restore_onboarded
    assert R.minor not in caplog.text
    guild.members = [back]
    assert await ob.gate_step(bot, guild) is None  # startup catch-up agrees: nothing to do


async def test_rejoin_restore_keeps_a_role_given_at_join_the_cache_lacks(bot):
    """vezina-9nf.71: the restore's full role list came from the join snapshot,
    so a role another bot or a moderator gave at join (not yet in the cache)
    was taken off again. It is built from the member fetched afresh."""
    guild = hub_guild()
    guild.roles.append(team_role(TOR))
    other_bot_role = fake_role("Level 1", 900)
    guild.roles.append(other_bot_role)
    await finished_profile(bot.db, 42)
    back = stale_cache(rejoined(guild))
    back.discord_roles.append(other_bot_role)  # given at join; the gateway hasn't told us
    await ob.Onboarding(bot).on_member_join(back)
    assert {r.name for r in back.discord_roles} == {R.minor, R.female, TOR, "Level 1"}
    back.edit.assert_awaited_once()


async def test_gate_keeps_a_role_the_cache_lacks(bot):
    """vezina-9nf.71: the gate sweep's full role list (Unverified in, team role
    out) keeps a role given since the cache was last updated."""
    guild = hub_guild()
    tor, other = team_role(TOR), fake_role("Level 1", 900)
    guild.roles.extend([tor, other])
    m = stale_cache(fake_member(43, guild=guild, roles=[tor]))
    m.discord_roles.append(other)
    guild.members = [m]
    assert await ob.gate_unonboarded(bot, guild) == 1
    assert {r.name for r in m.discord_roles} == {R.unverified, "Level 1"}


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
    await store.mark_minor(bot.db, 42)  # a minor role a moderator added; never finished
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
    await ob.handle_start(fake_interaction(bot, back))
    profile = await profile_of(bot.db, 42)  # the minor answer went with the purge
    assert (profile.is_minor, profile.gender) == (False, "unspecified")
    assert role_names(back) == {R.unspecified}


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
    await store.mark_minor(new_bot.db, 1)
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


# --- a minor role added by hand is remembered (vezina-2z4) -------------------


def minor_role(guild):
    return next(r for r in guild.roles if r.name == R.minor)


async def test_minor_role_added_by_hand_survives_leave_and_rejoin(bot):
    from vezina.cogs.teammods import standing_of

    guild = hub_guild()
    await finished_profile(bot.db, 42, minor=False, gender="male", team=None)
    before = fake_member(guild=guild, roles=[])
    after = fake_member(guild=guild, roles=[minor_role(guild)])
    await ob.Onboarding(bot).on_member_update(before, after)
    assert (await profile_of(bot.db, 42)).is_minor is True
    assert (await standing_of(bot.db, after)).is_minor  # team moderator checks see it

    back = rejoined(guild)  # Discord dropped every role
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.minor, R.male}


async def test_a_moderator_opts_an_assumed_adult_into_the_minor_role(bot):
    """Onboarding assumes an adult; the minor role a moderator then adds by hand
    is remembered, kept by restores and "Get started", and back on rejoin."""
    guild = hub_guild()
    member = fake_member(42, guild=guild)
    guild.members = [member]
    await ob.Onboarding(bot).on_member_join(member)
    await ob.handle_start(fake_interaction(bot, member))
    assert (await profile_of(bot.db, 42)).is_minor is False
    before = fake_member(42, guild=guild, roles=list(member.roles))
    member.roles.append(minor_role(guild))  # a moderator adds it
    await ob.Onboarding(bot).on_member_update(before, member)
    assert (await profile_of(bot.db, 42)).is_minor is True

    await ob.restore_onboarded(bot, guild)
    await ob.handle_start(fake_interaction(bot, member))
    assert role_names(member) == {R.minor, R.unspecified}
    back = rejoined(guild)  # Discord dropped every role
    guild.members = [back]
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.minor, R.unspecified}


async def test_minor_role_is_remembered_mid_onboarding(bot):
    guild = hub_guild()
    newcomer = fake_member(7, guild=guild, roles=[minor_role(guild)])
    await ob.Onboarding(bot).on_member_update(fake_member(7, guild=guild), newcomer)
    profile = await profile_of(bot.db, 7)
    assert profile.is_minor is True and profile.onboarded_at is None
    assert not await store.mark_minor(bot.db, 7)  # already recorded: no change


def role_by(guild, name):
    return next(r for r in guild.roles if r.name == name)


def audit_log(*entries):
    """guild.audit_logs(...) yielding `entries`, newest first."""

    async def entries_iter(**_kwargs):
        for entry in entries:
            yield entry

    return MagicMock(side_effect=entries_iter)


def role_removal(by, target, role, *, ago=0.0):
    from datetime import UTC, datetime, timedelta

    return SimpleNamespace(
        user_id=by,
        target=SimpleNamespace(id=target),
        before=SimpleNamespace(roles=[role]),
        created_at=datetime.now(UTC) - timedelta(seconds=ago),
    )


async def test_moderator_taking_the_minor_role_off_makes_them_an_adult(bot):
    """vezina-2z4 follow-up: the minor role a moderator removes isn't restored
    on rejoin; #mod-log says so, with who did it."""
    guild = hub_guild()
    minor, male = minor_role(guild), role_by(guild, R.male)
    guild.audit_logs = audit_log(role_removal(11, 42, minor))
    bot.journal = MagicMock()
    await finished_profile(bot.db, 42, minor=True, gender="male", team=None)
    before = fake_member(guild=guild, roles=[minor, male])
    after = fake_member(guild=guild, roles=[male])
    await ob.Onboarding(bot).on_member_update(before, after)
    assert (await profile_of(bot.db, 42)).is_minor is False
    bot.journal.write.assert_called_once_with(
        "minor_cleared",
        line="🔞 <@42>: minor role removed by <@11>; no longer treated as a minor",
        user_id=42,
        by=11,
    )

    back = rejoined(guild)  # Discord dropped every role
    await ob.Onboarding(bot).on_member_join(back)
    assert role_names(back) == {R.male}


async def test_minor_role_cleared_without_audit_log_access(bot):
    guild = hub_guild()
    minor = minor_role(guild)
    forbidden_log = discord.Forbidden(MagicMock(status=403), "Missing Access")
    guild.audit_logs = MagicMock(side_effect=forbidden_log)
    bot.journal = MagicMock()
    await finished_profile(bot.db, 42, team=None)
    female = role_by(guild, R.female)
    before = fake_member(guild=guild, roles=[minor, female])
    await ob.Onboarding(bot).on_member_update(before, fake_member(guild=guild, roles=[female]))
    assert (await profile_of(bot.db, 42)).is_minor is False
    bot.journal.write.assert_called_once_with(
        "minor_cleared",
        line="🔞 <@42>: minor role removed; no longer treated as a minor",
        user_id=42,
        by=None,
    )


async def test_the_bots_own_minor_role_removals_keep_it(bot):
    """Exile strips every role, a wholesale strip takes the gender role too, and
    the audit log names the bot: none of them is a moderator's correction."""
    from vezina.exile import store as exile_store

    guild = hub_guild()
    minor, female = minor_role(guild), role_by(guild, R.female)
    bot.user = SimpleNamespace(id=999)
    guild.audit_logs = audit_log(role_removal(999, 42, minor))
    cog = ob.Onboarding(bot)
    await finished_profile(bot.db, 42, team=None)

    def update(after_roles):
        before = fake_member(guild=guild, roles=[minor, female])
        return cog.on_member_update(before, fake_member(guild=guild, roles=after_roles))

    await update([female])  # the audit log says the bot did it
    await update([])  # gender role gone too: a wholesale strip
    await exile_store.add(bot.db, 42, "", None)
    guild.audit_logs = audit_log()
    await update([female])  # exiled
    assert (await profile_of(bot.db, 42)).is_minor is True


async def test_an_old_audit_entry_is_not_taken_for_the_remover(bot):
    guild = hub_guild()
    minor = minor_role(guild)
    guild.audit_logs = audit_log(role_removal(999, 42, minor, ago=3600))
    bot.user = SimpleNamespace(id=999)
    await finished_profile(bot.db, 42, team=None)
    female = role_by(guild, R.female)
    before = fake_member(guild=guild, roles=[minor, female])
    await ob.Onboarding(bot).on_member_update(before, fake_member(guild=guild, roles=[female]))
    assert (await profile_of(bot.db, 42)).is_minor is False  # remover unknown, not the bot


async def test_minor_roles_added_while_offline_are_remembered_on_ready(bot):
    guild = hub_guild()
    await finished_profile(bot.db, 42, minor=False, gender="male", team=None)
    held = fake_member(42, guild=guild, roles=[minor_role(guild)])
    held.guild_permissions = staff_perms()
    guild.members = [held]
    bot.guilds = [guild]
    await ob.Onboarding(bot).on_ready()
    assert (await profile_of(bot.db, 42)).is_minor is True


# --- the onboarding gate holds while the bot was down (vezina-d7e) -----------


async def no_sleep(_delay):
    return None


async def test_failed_unverified_on_join_is_retried_with_backoff(bot, monkeypatch):
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(ob.asyncio, "sleep", sleep)
    guild = hub_guild()
    member = fake_member(guild=guild)
    guild.members = [member]
    attempts = iter([forbidden(), forbidden(), None])  # the third try works

    async def add_roles(*roles, **kw):
        outcome = next(attempts)
        if outcome is not None:
            raise outcome
        member.roles.extend(roles)

    member.add_roles.side_effect = add_roles
    await ob.Onboarding(bot).on_member_join(member)
    assert role_names(member) == {R.unverified}
    assert sleeps == list(gate.UNVERIFIED_RETRY_DELAYS[:2])


async def test_unverified_retry_stops_once_it_no_longer_applies(bot, monkeypatch):
    from vezina.exile import store as exile_store

    monkeypatch.setattr(ob.asyncio, "sleep", no_sleep)
    guild = hub_guild()
    gone = fake_member(1, guild=guild)  # left: not in guild.members
    gone.add_roles.side_effect = forbidden()
    assert not await gate.send_to_onboarding(bot, gone, (1.0, 1.0))
    assert gone.add_roles.await_count == 1

    exiled = fake_member(2, guild=guild)
    finished = fake_member(3, guild=guild)
    guild.members = [exiled, finished]
    for m in (exiled, finished):
        m.add_roles.side_effect = forbidden()
    await exile_store.add(bot.db, 2, "", None)
    await finished_profile(bot.db, 3)
    assert not await gate.send_to_onboarding(bot, exiled, (1.0, 1.0))
    assert not await gate.send_to_onboarding(bot, finished, (1.0, 1.0))
    assert exiled.add_roles.await_count == finished.add_roles.await_count == 1


async def test_sweep_gates_members_who_joined_while_the_bot_was_down(bot):
    from vezina.exile import store as exile_store

    guild = hub_guild()
    missed, exiled = fake_member(1, guild=guild), fake_member(2, guild=guild)
    robot = fake_member(3, guild=guild, bot=True)
    for m in (missed, exiled):
        m.guild_permissions = staff_perms()
    guild.members = [missed, exiled, robot]
    await exile_store.add(bot.db, 2, "", None)  # cogs.exile gives them Exiled instead
    bot.guilds = [guild]
    cog = ob.Onboarding(bot)
    await cog.sweep.coro(cog)
    assert role_names(missed) == {R.unverified}
    assert role_names(exiled) == role_names(robot) == set()
    assert await ob.gate_sweep(bot, guild) == 0  # idempotent


async def test_sweep_waits_for_existing_members_to_be_known(new_bot):
    guild = hub_guild()
    member = fake_member(1, guild=guild)
    member.guild_permissions = staff_perms()
    guild.members = [member]
    assert await ob.gate_sweep(new_bot, guild) == 0
    assert role_names(member) == set()


async def test_gate_spares_a_member_who_finished_onboarding_meanwhile(bot, monkeypatch):
    guild = hub_guild()
    tor = team_role(TOR)
    guild.roles.append(tor)
    done = fake_member(1, guild=guild, roles=[tor])
    done.guild_permissions = staff_perms()
    guild.members = [done]
    await finished_profile(bot.db, 1)

    async def stale(_db):  # read before they finished
        return {}

    monkeypatch.setattr(ob.store, "onboarded_profiles", stale)
    assert await ob.gate_unonboarded(bot, guild) == 0
    assert role_names(done) == {TOR}


def test_sweep_runs_every_ten_minutes():
    assert ob.Onboarding.sweep.minutes == ob.GATE_SWEEP_MINUTES == 10


# --- self-service role commands are paced (vezina-h7o) ------------------------


@pytest.mark.parametrize(
    "command",
    [
        ob.Onboarding.news_join,
        ob.Onboarding.news_leave,
    ],
    ids=lambda c: c.qualified_name,
)
async def test_role_toggles_have_a_per_member_cooldown(command):
    from datetime import UTC, datetime

    from discord import app_commands

    now = datetime.now(UTC)
    member = SimpleNamespace(user=SimpleNamespace(id=1), created_at=now)
    other = SimpleNamespace(user=SimpleNamespace(id=2), created_at=now)
    assert all([await check(member) for check in command.checks])
    assert all([await check(other) for check in command.checks])
    with pytest.raises(app_commands.CommandOnCooldown):
        for check in command.checks:
            await check(member)


async def test_gate_waits_for_a_member_finishing_onboarding(bot):
    """The sweep runs while the last click applies the completion roles (before
    onboarding is marked done): it must not put Unverified back."""
    import asyncio

    guild = hub_guild()
    member = fake_member(1, guild=guild, roles=[role_by(guild, R.unverified)])
    member.guild_permissions = staff_perms()
    guild.members = [member]
    await store.set_gender(bot.db, 1, "male")
    await store.assume_defaults(bot.db, 1)
    gate: list[asyncio.Task] = []
    apply = member.edit.side_effect

    async def edit(roles, **kw):
        apply(roles, **kw)
        gate.append(asyncio.create_task(ob.gate_unonboarded(bot, guild)))
        await asyncio.sleep(0.05)  # let the sweep run as far as it can

    member.edit.side_effect = edit
    await ob.current_screen(bot, member)
    assert await gate[0] == 0
    assert role_names(member) == {R.male}


# --- team roles with permissions are never handed back -----------------------


async def test_restores_skip_a_team_role_that_grants_permissions(bot, caplog):
    guild = hub_guild()
    tor = team_role(TOR, discord.Permissions(manage_messages=True))
    guild.roles.append(tor)
    await finished_profile(bot.db, 42)
    back = rejoined(guild)
    await gate.admit(bot, back)  # rejoin, and an exile lifted (cogs.exile.release)
    assert role_names(back) == {R.minor, R.female}
    assert "not giving team role 'Toronto Maple Leafs'" in caplog.text
    assert "manage_messages" in caplog.text

    member = fake_member(7, guild=guild, roles=[role_by(guild, R.unverified)])
    await finished_profile(bot.db, 7, minor=False, gender="male")
    guild.members = [member]
    assert await ob.restore_onboarded(bot, guild) == 1  # startup catch-up
    assert role_names(member) == {R.male}


async def test_restore_onboarded_skips_a_member_holding_exiled_unlisted(bot):
    """A release cut short leaves a finished member holding Exiled, unlisted:
    cogs.exile.release_unlisted lets them out on startup, concurrently. A
    restore built from the roles they hold would send Exiled back with it."""
    guild = hub_guild()
    exiled = fake_role(R.exiled)
    guild.roles.append(exiled)
    member = fake_member(7, guild=guild, roles=[exiled])
    guild.members = [member]
    await finished_profile(bot.db, 7, minor=False, gender="male", team=None)
    assert await ob.restore_onboarded(bot, guild) == 0
    member.edit.assert_not_awaited()
    member.add_roles.assert_not_awaited()
    assert role_names(member) == {R.exiled}


async def test_a_hand_added_minor_role_is_mod_logged_once(bot):
    guild = hub_guild()
    minor, male = minor_role(guild), role_by(guild, R.male)
    bot.journal = MagicMock()
    await finished_profile(bot.db, 42, minor=False, gender="male", team=None)
    before = fake_member(guild=guild, roles=[male])
    after = fake_member(guild=guild, roles=[minor, male])
    await ob.Onboarding(bot).on_member_update(before, after)
    bot.journal.write.assert_called_once_with(
        "minor_marked",
        line="🔞 <@42>: minor role added by hand; kept across rejoins",
        user_id=42,
    )
    bot.journal.write.reset_mock()
    await ob.Onboarding(bot).on_member_update(before, after)  # already stored: quiet
    bot.journal.write.assert_not_called()


# --- vezina-9nf.36: the role checked is the role given -------------------------


async def test_the_team_role_checked_is_the_one_given(bot, caplog):
    """Role names aren't unique: with a plain "Toronto Maple Leafs" below a
    permissioned one, the guard checked the plain role while the restore gave
    the other. The role about to be given is the one checked."""
    guild = hub_guild()
    plain, staff = team_role(TOR), team_role(TOR, discord.Permissions(manage_messages=True))
    guild.roles += [plain, staff]  # lowest first, as in guild.roles
    await finished_profile(bot.db, 42)
    back = rejoined(guild)
    await gate.admit(bot, back)
    assert staff not in back.roles
    assert role_names(back) == {R.minor, R.female}
    assert "not giving team role 'Toronto Maple Leafs'" in caplog.text


async def test_setup_warns_about_self_service_roles_granting_dangerous_permissions(bot):
    """Members get these roles by themselves: /setup names any dangerous
    permission they grant, but changes and refuses nothing (a hand-made role
    may still hold Discord's old defaults, Mention @everyone among them)."""
    assert (25, ob.self_service_roles_step) in ob.Onboarding.setup_steps
    guild = hub_guild()
    for r in guild.roles:
        r.permissions = discord.Permissions(send_messages=True)  # harmless
    assert await ob.self_service_roles_step(bot, guild) is None
    role_by(guild, R.female).permissions = discord.Permissions(mention_everyone=True)
    role_by(guild, R.news).permissions = discord.Permissions(
        send_messages=True, manage_messages=True, mention_everyone=True
    )
    role_by(guild, R.swear_jar).permissions = discord.Permissions(administrator=True)
    team = team_role(TOR, discord.Permissions(manage_messages=True))  # refused elsewhere
    guild.roles.append(team)
    assert await ob.self_service_roles_step(bot, guild) == (
        "⚠️ @Female grants Mention @everyone: ordinary members get it; "
        "remove it (Server Settings → Roles)\n"
        "⚠️ @News Feed grants Manage Messages, Mention @everyone: ordinary members "
        "get it; remove them (Server Settings → Roles)\n"
        "⚠️ @Swear Jar grants Administrator: ordinary members get it; "
        "remove it (Server Settings → Roles)"
    )
    member = fake_member(guild=guild, roles=[role_by(guild, R.unverified)])
    await finished_profile(bot.db, 42, minor=False)
    await gate.restore_member(bot, member, await profile_of(bot.db, 42))
    assert role_names(member) == {R.female}  # still given


# --- vezina-9nf.39: minor roles taken off while the bot was offline ------------


def role_update(by, target, *, removed=(), added=()):
    """A member_role_update audit entry: `removed` and `added` roles."""
    return SimpleNamespace(
        user_id=by,
        target=SimpleNamespace(id=target),
        before=SimpleNamespace(roles=list(removed)),
        after=SimpleNamespace(roles=list(added)),
    )


async def minor_without_the_role(bot, entries):
    """Member 42 finished onboarding as a minor and is here without the minor
    role; the audit log holds `entries(minor, female)` (newest first). The
    bot's own user id is 999."""
    guild = hub_guild()
    minor, female = minor_role(guild), role_by(guild, R.female)
    guild.audit_logs = audit_log(*entries(minor, female))
    await finished_profile(bot.db, 42, team=None)
    member = fake_member(42, guild=guild, roles=[female])
    guild.members = [member]
    bot.guilds = [guild]
    bot.journal = MagicMock()
    bot.user = SimpleNamespace(id=999)
    return guild, member


async def test_a_minor_role_a_moderator_took_off_while_offline_is_forgotten(bot):
    """On startup the restore used to add it straight back, silently: the
    audit log shows a moderator took it off, so it is forgotten as it would
    have been live (and #mod-log says so)."""
    _, member = await minor_without_the_role(
        bot,
        lambda minor, _: [
            role_update(7, 50, removed=[minor]),  # someone else's
            role_update(11, 42, removed=[minor]),
            role_update(11, 42, added=[minor]),  # older: the mistaken mark
        ],
    )
    await ob.Onboarding(bot).on_ready()
    assert role_names(member) == {R.female}
    assert (await profile_of(bot.db, 42)).is_minor is False
    bot.journal.write.assert_called_once_with(
        "minor_cleared",
        line="🔞 <@42>: minor role removed by <@11> while the bot was offline; "
        "no longer treated as a minor",
        user_id=42,
        by=11,
    )


@pytest.mark.parametrize(
    "entries",
    [
        lambda minor, female: [],  # a rejoin while offline: Discord dropped every role
        lambda minor, female: [role_update(999, 42, removed=[minor])],  # the bot's own
        lambda minor, female: [role_update(11, 42, removed=[minor, female])],  # wholesale
        lambda minor, female: [  # put back since
            role_update(11, 42, added=[minor]),
            role_update(11, 42, removed=[minor]),
        ],
    ],
    ids=["no-entry", "by-the-bot", "wholesale-strip", "re-added"],
)
async def test_a_minor_role_lost_otherwise_while_offline_is_restored(bot, entries):
    guild, member = await minor_without_the_role(bot, entries)
    assert await ob.restore_onboarded(bot, guild) == 1
    assert role_names(member) == {R.minor, R.female}
    assert (await profile_of(bot.db, 42)).is_minor is True
    bot.journal.write.assert_not_called()


async def test_a_minor_role_is_restored_without_audit_log_access(bot):
    guild, member = await minor_without_the_role(bot, lambda minor, female: [])
    guild.audit_logs = MagicMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    assert await ob.restore_onboarded(bot, guild) == 1
    assert role_names(member) == {R.minor, R.female}
    assert (await profile_of(bot.db, 42)).is_minor is True


# --- gender roles (and roles the bot doesn't manage) given by hand (vezina-hvd)


async def test_a_gender_role_given_by_hand_is_stored_and_the_others_go(bot):
    guild = hub_guild()
    unspecified, female = role_by(guild, R.unspecified), role_by(guild, R.female)
    await finished_profile(bot.db, 42, minor=False, gender="unspecified", team=None)
    before = fake_member(42, guild=guild, roles=[unspecified])
    after = fake_member(42, guild=guild, roles=[unspecified, female])
    await ob.Onboarding(bot).on_member_update(before, after)
    assert (await profile_of(bot.db, 42)).gender == "female"
    assert role_names(after) == {R.female}
    # a rejoin (no roles left) gets the hand-given gender back, not the old one
    rejoined = fake_member(42, guild=guild)
    await gate.admit(bot, rejoined)
    assert role_names(rejoined) == {R.female}


async def test_the_bots_own_gender_add_changes_nothing(bot):
    """A restore adds the stored gender's role: no profile change, no edit."""
    guild = hub_guild()
    male = role_by(guild, R.male)
    await finished_profile(bot.db, 42, minor=False, gender="male", team=None)
    before = fake_member(42, guild=guild)
    after = fake_member(42, guild=guild, roles=[male])
    assert not await ob.gender_role_given(bot, before, after)
    after.edit.assert_not_awaited()
    after.remove_roles.assert_not_awaited()
    assert (await profile_of(bot.db, 42)).gender == "male"


async def test_a_gender_role_given_while_offline_survives_the_startup_restore(bot):
    guild = hub_guild()
    unspecified, male = role_by(guild, R.unspecified), role_by(guild, R.male)
    await finished_profile(bot.db, 1, minor=False, gender="unspecified", team=None)
    member = fake_member(1, guild=guild, roles=[unspecified, male])  # Male added offline
    guild.members = [member]
    bot.guilds = [guild]
    await ob.Onboarding(bot).on_ready()
    assert (await profile_of(bot.db, 1)).gender == "male"
    assert role_names(member) == {R.male}


async def test_restores_keep_a_hand_given_role_the_bot_doesnt_manage(bot):
    """A role moderators give by hand that the bot doesn't manage (Women in
    Hockey, out of the layout since 1.2): neither the startup restore nor a
    later gender change takes it off."""
    guild = hub_guild()
    unspecified, wih = role_by(guild, R.unspecified), role_by(guild, HAND_GIVEN)
    male = role_by(guild, R.male)
    await finished_profile(bot.db, 1, minor=False, gender="unspecified", team=None)
    member = fake_member(1, guild=guild, roles=[unspecified, wih])
    guild.members = [member]
    bot.guilds = [guild]
    await ob.Onboarding(bot).on_ready()
    assert role_names(member) == {R.unspecified, HAND_GIVEN}
    before = fake_member(1, guild=guild, roles=list(member.roles))
    member.roles.append(male)
    await ob.Onboarding(bot).on_member_update(before, member)
    assert role_names(member) == {R.male, HAND_GIVEN}


async def test_a_gender_given_by_hand_during_a_restore_stands(bot, monkeypatch):
    """restore_onboarded reads every profile once: one whose gender a
    moderator changed by hand meanwhile is re-read under the member lock, so
    the restore keeps the hand-given gender instead of undoing it."""
    guild = hub_guild()
    unspecified, female = role_by(guild, R.unspecified), role_by(guild, R.female)
    await finished_profile(bot.db, 1, minor=False, gender="unspecified", team=None)
    member = fake_member(1, guild=guild, roles=[unspecified])
    guild.members = [member]

    async def hand_change_meanwhile(*_args):  # after the snapshot, before restoring
        before = fake_member(1, guild=guild, roles=list(member.roles))
        member.roles.append(female)
        assert await ob.gender_role_given(bot, before, member)
        return []

    monkeypatch.setattr(ob, "minor_roles_taken_offline", hand_change_meanwhile)
    await ob.restore_onboarded(bot, guild)
    assert role_names(member) == {R.female}
    assert (await profile_of(bot.db, 1)).gender == "female"


async def test_a_gender_role_given_reads_the_profile_under_the_member_lock(bot):
    """Another change of the member's gender stored while this one waited on
    the lock is read: the bot's own add of that gender then changes nothing."""
    import asyncio

    from vezina.onboarding.locks import member_lock

    guild = hub_guild()
    female = role_by(guild, R.female)
    await finished_profile(bot.db, 1, minor=False, gender="unspecified", team=None)
    before = fake_member(1, guild=guild)
    after = fake_member(1, guild=guild, roles=[female])
    async with member_lock(1):
        task = asyncio.create_task(ob.gender_role_given(bot, before, after))
        await asyncio.sleep(0)
        await store.set_gender(bot.db, 1, "female")
    assert not await task
    after.edit.assert_not_awaited()
    after.remove_roles.assert_not_awaited()


@pytest.mark.parametrize("custom_id", ["gender:approve:7", "gender:deny:7", "gender:overrule:7"])
async def test_an_old_gender_request_button_takes_its_buttons_off(bot, member, custom_id):
    template = ob.RetiredGenderRequestButton.__discord_ui_compiled_template__
    match = template.fullmatch(custom_id)
    assert match is not None
    click = fake_interaction(bot, member)
    item = await ob.RetiredGenderRequestButton.from_custom_id(click, MagicMock(), match)
    await item.callback(click)
    edit = edited(click)
    assert edit["view"] is None and "give the gender role by hand" in edit["content"]
