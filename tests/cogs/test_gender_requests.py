import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.cogs.test_onboarding import (
    CFG,
    R,
    fake_guild,
    fake_member,
    fake_role,
    invoke,
    profile_of,
    role_names,
)
from vezina import names
from vezina.cogs import gender_requests as gr
from vezina.onboarding import requests, store


@pytest.fixture
def guild():
    guild = fake_guild()
    approvals = MagicMock(spec=discord.TextChannel)
    approvals.name = names.MOD_APPROVALS
    approvals.send = AsyncMock(return_value=SimpleNamespace(id=555))
    guild.text_channels = [approvals]
    guild.members = {}
    guild.get_member = lambda uid: guild.members.get(uid)
    return guild


@pytest.fixture
def requester(guild):
    member = fake_member(guild, user_id=42)
    member.mention = "<@42>"
    member.send = AsyncMock()
    guild.members[42] = member
    return member


@pytest.fixture
def moderator(guild):
    mod = fake_member(guild, user_id=9)
    mod.mention = "<@9>"
    mod.roles = [fake_role(R.moderator)]
    mod.guild_permissions = discord.Permissions.none()
    return mod


@pytest.fixture
def bot(db):
    return SimpleNamespace(db=db, config=CFG, add_dynamic_items=MagicMock(), fetch_user=AsyncMock())


def interaction(bot, user, message=None) -> Any:  # duck-typed discord.Interaction
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    return SimpleNamespace(
        client=bot,
        user=user,
        guild=user.guild,
        response=response,
        message=message,
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def request_of(db, request_id) -> requests.GenderRequest:
    req = await requests.get(db, request_id)
    assert req is not None
    return req


async def pending_of(db, user_id) -> requests.GenderRequest:
    req = await requests.pending_for(db, user_id)
    assert req is not None
    return req


def reply_text(inter):
    assert inter.response.send_message.await_args.kwargs["ephemeral"] is True
    return inter.response.send_message.await_args.args[0]


def approvals(guild):
    return guild.text_channels[0]


async def onboarded(db, user_id=42, gender="male"):
    await store.set_minor(db, user_id, False)
    await store.set_gender(db, user_id, gender)
    await store.complete_onboarding(db, user_id)


async def make_request(bot, requester, gender="female", reason="wrong pick"):
    inter = interaction(bot, requester)
    await gr.handle_request(inter, gender, reason)
    return inter


# --- /gender-request ---------------------------------------------------------


async def test_request_posts_to_mod_approvals(bot, guild, requester):
    await onboarded(bot.db)
    inter = await make_request(bot, requester)
    assert "sent to the moderators" in reply_text(inter)
    kwargs = approvals(guild).send.await_args.kwargs
    assert kwargs["allowed_mentions"].roles is False and kwargs["allowed_mentions"].users is False
    fields = {f.name: f.value for f in kwargs["embed"].fields}
    assert fields["Current"] == "Male" and fields["Requested"] == "Female"
    assert fields["Reason"] == "wrong pick"
    req = await pending_of(bot.db, 42)
    assert req.requested == "female" and req.message_id == 555 and req.reason == "wrong pick"
    ids = [item.custom_id for item in kwargs["view"].children]
    assert ids == [f"gender:approve:{req.id}", f"gender:deny:{req.id}"]


@pytest.mark.parametrize(
    ("setup_gender", "requested", "expected"),
    [(None, "female", "finish onboarding"), ("male", "male", "already your profile gender")],
)
async def test_request_refused(bot, guild, requester, setup_gender, requested, expected):
    if setup_gender:
        await onboarded(bot.db, gender=setup_gender)
    inter = await make_request(bot, requester, requested)
    assert expected in reply_text(inter)
    approvals(guild).send.assert_not_awaited()
    assert await requests.pending_for(bot.db, 42) is None


async def test_second_request_while_pending_refused(bot, guild, requester):
    await onboarded(bot.db)
    await make_request(bot, requester)
    inter = await make_request(bot, requester, "unspecified")
    assert "pending request" in reply_text(inter)
    assert approvals(guild).send.await_count == 1


async def test_request_without_channel(bot, guild, requester):
    await onboarded(bot.db)
    guild.text_channels = []
    inter = await make_request(bot, requester)
    assert "aren't set up" in reply_text(inter)
    assert await requests.pending_for(bot.db, 42) is None


async def test_request_post_failure_marks_failed(bot, guild, requester):
    await onboarded(bot.db)
    approvals(guild).send.side_effect = discord.HTTPException(MagicMock(status=500), "boom")
    inter = await make_request(bot, requester)
    assert "went wrong" in reply_text(inter)
    assert await requests.pending_for(bot.db, 42) is None


# --- Approve / deny ----------------------------------------------------------


async def pending_id(bot, requester, gender="female"):
    await onboarded(bot.db)
    await make_request(bot, requester, gender)
    return (await pending_of(bot.db, 42)).id


def request_message(guild):
    return SimpleNamespace(embeds=[approvals(guild).send.await_args.kwargs["embed"]])


async def test_approve(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    inter = interaction(bot, moderator, request_message(guild))
    await gr.handle_decision(inter, rid, True)
    assert (await profile_of(bot.db, 42)).gender == "female"
    assert role_names(requester) == {R.female}
    req = await request_of(bot.db, rid)
    assert req.status == requests.APPROVED and req.handled_by == 9
    edit = inter.edit_original_response.await_args.kwargs
    assert {f.name: f.value for f in edit["embed"].fields}["Approved by"] == "<@9>"
    assert edit["embed"].fields[0].name == "Member"
    assert all(item.disabled for item in edit["view"].children)
    assert "approved" in requester.send.await_args.args[0]


async def test_deny(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    inter = interaction(bot, moderator, request_message(guild))
    await gr.handle_decision(inter, rid, False)
    assert (await profile_of(bot.db, 42)).gender == "male"
    requester.add_roles.assert_not_awaited()
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    edit = inter.edit_original_response.await_args.kwargs
    assert "Denied by" in [f.name for f in edit["embed"].fields]
    assert "denied" in requester.send.await_args.args[0]


async def test_non_moderator_cannot_decide(bot, guild, requester):
    rid = await pending_id(bot, requester)
    fan = fake_member(guild, user_id=5)
    fan.guild_permissions = discord.Permissions.none()
    inter = interaction(bot, fan)
    await gr.handle_decision(inter, rid, True)
    assert "Only moderators" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.PENDING


async def test_manage_guild_may_decide(bot, guild, requester):
    rid = await pending_id(bot, requester)
    admin = fake_member(guild, user_id=5)
    admin.mention = "<@5>"
    admin.guild_permissions = discord.Permissions(manage_guild=True)
    await gr.handle_decision(interaction(bot, admin), rid, False)
    assert (await request_of(bot.db, rid)).status == requests.DENIED


async def test_member_left_still_updates_profile(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    del guild.members[42]
    dm_user = SimpleNamespace(send=AsyncMock(side_effect=discord.Forbidden(MagicMock(), "no")))
    bot.fetch_user.return_value = dm_user
    inter = interaction(bot, moderator, request_message(guild))
    await gr.handle_decision(inter, rid, True)
    assert (await profile_of(bot.db, 42)).gender == "female"
    requester.add_roles.assert_not_awaited()
    bot.fetch_user.assert_awaited_once_with(42)
    inter.edit_original_response.assert_awaited_once()


async def test_double_handling(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    await gr.handle_decision(interaction(bot, moderator, request_message(guild)), rid, True)
    second = interaction(bot, moderator, request_message(guild))
    await gr.handle_decision(second, rid, False)
    assert "already handled" in reply_text(second)
    second.edit_original_response.assert_not_awaited()
    assert (await request_of(bot.db, rid)).status == requests.APPROVED
    unknown = interaction(bot, moderator)
    await gr.handle_decision(unknown, 999, True)
    assert "already handled" in reply_text(unknown)


# --- Buttons and cog ---------------------------------------------------------


async def test_dynamic_button_round_trip():
    button = gr.DecisionButton(False, 17)
    match = re.fullmatch(gr.DecisionButton.__discord_ui_compiled_template__, button.custom_id)
    assert match is not None
    inter = MagicMock(spec=discord.Interaction)
    restored = await gr.DecisionButton.from_custom_id(inter, button.item, match)
    assert (restored.approve, restored.request_id) == (False, 17)


async def test_cog_registers_dynamic_items(bot):
    await gr.GenderRequests(bot).cog_load()
    bot.add_dynamic_items.assert_called_once_with(gr.DecisionButton)


async def test_command_passes_choice_value(bot, requester, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(gr, "handle_request", handler)
    inter = interaction(bot, requester)
    choice = discord.app_commands.Choice(name="Female", value="female")
    cog = gr.GenderRequests(bot)
    await invoke(cog.gender_request, cog, inter, choice)
    handler.assert_awaited_once_with(inter, "female", None)


async def test_moderator_cannot_decide_own_request(bot, guild, requester):
    requester.guild_permissions = discord.Permissions(manage_guild=True)
    rid = await pending_id(bot, requester)
    inter = interaction(bot, requester, request_message(guild))
    await gr.handle_decision(inter, rid, True)
    assert "Another moderator" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.PENDING


async def test_role_failure_still_closes_the_request_cleanly(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    requester.add_roles.side_effect = discord.Forbidden(MagicMock(status=403), "hierarchy")
    inter = interaction(bot, moderator, request_message(guild))
    await gr.handle_decision(inter, rid, True)
    inter.response.defer.assert_awaited_once()
    inter.edit_original_response.assert_awaited_once()  # buttons disabled anyway
    assert "roles couldn't be changed" in inter.followup.send.await_args.args[0]
    assert "approved" in requester.send.await_args.args[0]


async def test_request_cooldown_after_a_denial(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    await gr.handle_decision(interaction(bot, moderator, request_message(guild)), rid, False)
    inter = await make_request(bot, requester)
    assert "wait an hour" in reply_text(inter)
