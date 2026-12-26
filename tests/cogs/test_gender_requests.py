import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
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
    invoke,
    role_names,
)
from vezina import names
from vezina.cogs import gender_requests as gr
from vezina.config import Config
from vezina.onboarding import requests, store
from vezina.onboarding.flow import Profile

CFG = Config()
R = CFG.roles
HUB_ROLES = (R.unverified, R.minor, R.male, R.female, R.unspecified, R.women_in_hockey, R.news)


async def profile_of(db, user_id) -> Profile:
    profile = await store.get_profile(db, user_id)
    assert profile is not None
    return profile


@pytest.fixture
def guild():
    approvals = fake_channel(names.MOD_APPROVALS)
    approvals.send = AsyncMock(return_value=SimpleNamespace(id=555))
    return fake_guild(roles=[fake_role(n) for n in HUB_ROLES], channels=[approvals])


@pytest.fixture
def requester(guild):
    member = fake_member(42, guild=guild)
    guild.members.append(member)
    return member


@pytest.fixture
def moderator(guild):
    return fake_member(9, guild=guild, roles=[fake_role(R.moderator)])


@pytest.fixture
def bot(db):
    return SimpleNamespace(db=db, config=CFG, add_dynamic_items=MagicMock(), fetch_user=AsyncMock())


def interaction(bot, user, message=None) -> Any:  # duck-typed discord.Interaction
    return fakes.fake_interaction(client=bot, user=user, guild=user.guild, message=message)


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
    await store.set_gender(db, user_id, gender)
    await store.assume_defaults(db, user_id)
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


async def test_an_approved_request_replaces_the_gender_onboarding_assumed(
    bot, guild, requester, moderator
):
    """Onboarding no longer asks: a new member is "unspecified" until a
    moderator approves a request, which opens /women-in-hockey."""
    from vezina.cogs import onboarding as ob

    await ob.handle_start(interaction(bot, requester))  # "Get started"
    assert (await profile_of(bot.db, 42)).gender == "unspecified"
    assert role_names(requester) == {R.unspecified}
    cog = ob.Onboarding(cast(Any, bot))
    refused = interaction(bot, requester)
    await invoke(cog.wih_join, cog, refused)
    assert "/gender-request" in reply_text(refused)

    await make_request(bot, requester, "female")
    fields = {f.name: f.value for f in approvals(guild).send.await_args.kwargs["embed"].fields}
    assert fields["Current"] == "Not specified" and fields["Requested"] == "Female"
    rid = (await pending_of(bot.db, 42)).id
    await gr.handle_decision(interaction(bot, moderator, request_message(guild)), rid, True)
    assert (await profile_of(bot.db, 42)).gender == "female"
    assert role_names(requester) == {R.female}
    await invoke(cog.wih_join, cog, interaction(bot, requester))
    assert role_names(requester) == {R.female, R.women_in_hockey}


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
    fan = fake_member(5, guild=guild)
    inter = interaction(bot, fan)
    await gr.handle_decision(inter, rid, True)
    assert "Only moderators" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.PENDING


async def test_manage_guild_may_decide(bot, guild, requester):
    rid = await pending_id(bot, requester)
    admin = fake_member(5, guild=guild, perms=discord.Permissions(manage_guild=True))
    await gr.handle_decision(interaction(bot, admin), rid, False)
    assert (await request_of(bot.db, rid)).status == requests.DENIED


async def test_member_left_still_updates_profile(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    guild.members.remove(requester)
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


async def test_overrule_button_round_trip():
    button = gr.OverruleButton(17)
    assert button.custom_id == "gender:overrule:17"
    assert (
        re.fullmatch(gr.DecisionButton.__discord_ui_compiled_template__, "gender:overrule:17")
        is None
    )
    match = re.fullmatch(gr.OverruleButton.__discord_ui_compiled_template__, button.custom_id)
    assert match is not None
    inter = MagicMock(spec=discord.Interaction)
    restored = await gr.OverruleButton.from_custom_id(inter, button.item, match)
    assert restored.request_id == 17


async def test_cog_registers_dynamic_items(bot):
    await gr.GenderRequests(bot).cog_load()
    bot.add_dynamic_items.assert_called_once_with(gr.DecisionButton, gr.OverruleButton)


async def test_cog_unload_unregisters_dynamic_items(bot):
    """A reloaded cog must not leave the old button classes registered."""
    bot.remove_dynamic_items = MagicMock()
    await gr.GenderRequests(bot).cog_unload()
    bot.remove_dynamic_items.assert_called_once_with(gr.DecisionButton, gr.OverruleButton)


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


# --- Pending requests nobody can handle any more ----------------------------


async def test_retry_after_a_failed_post_is_not_on_cooldown(bot, guild, requester):
    await onboarded(bot.db)
    approvals(guild).send.side_effect = discord.HTTPException(MagicMock(status=500), "boom")
    await make_request(bot, requester)
    approvals(guild).send.side_effect = None
    inter = await make_request(bot, requester)  # "please try again later": it works
    assert "sent to the moderators" in reply_text(inter)
    assert (await pending_of(bot.db, 42)).message_id == 555


def post_deleted(guild):
    approvals(guild).fetch_message = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404), "gone")
    )


def assert_denial_note(guild, rid):
    """The last #mod-approvals post: the denial note with its overrule button."""
    kwargs = approvals(guild).send.await_args.kwargs
    assert kwargs["embed"].title == "Gender change request denied"
    assert kwargs["allowed_mentions"].users is False
    assert [item.custom_id for item in kwargs["view"].children] == [f"gender:overrule:{rid}"]


async def test_deleted_post_counts_as_a_denial(bot, guild, requester):
    """Found on the member's next /gender-request: denied, the member told by
    DM as for the Deny button, and the denial's cooldown applies."""
    rid = await pending_id(bot, requester)
    post_deleted(guild)
    inter = await make_request(bot, requester, "unspecified")
    approvals(guild).fetch_message.assert_awaited_once_with(555)
    req = await request_of(bot.db, rid)
    assert req.status == requests.DENIED and req.handled_by is None
    assert "denied" in requester.send.await_args.args[0]
    assert_denial_note(guild, rid)
    assert "wait an hour" in reply_text(inter)
    assert await requests.pending_for(bot.db, 42) is None
    assert (await profile_of(bot.db, 42)).gender == "male"


async def test_after_a_deleted_post_the_member_may_ask_again_later(bot, guild, requester):
    rid = await pending_id(bot, requester)
    post_deleted(guild)
    old = (datetime.now(UTC) - 2 * gr.REQUEST_COOLDOWN).isoformat()
    await bot.db.execute("UPDATE gender_requests SET created_at = ? WHERE id = ?", (old, rid))
    inter = await make_request(bot, requester, "unspecified")
    assert "sent to the moderators" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    new = await pending_of(bot.db, 42)
    assert new.id != rid and new.requested == "unspecified"


@pytest.mark.parametrize(
    "fetch",
    [
        AsyncMock(return_value=SimpleNamespace(id=555)),  # still there
        AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "flaky")),
    ],
)
async def test_request_with_a_live_post_still_blocks(bot, guild, requester, fetch):
    rid = await pending_id(bot, requester)
    approvals(guild).fetch_message = fetch
    inter = await make_request(bot, requester, "unspecified")
    assert "pending request" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.PENDING


async def test_request_never_posted_is_replaced_once_stale(bot, guild, requester):
    """The bot stopped between saving a request and posting it."""
    await onboarded(bot.db)
    rid = await requests.create(bot.db, 42, "female", None)
    inter = await make_request(bot, requester)  # just saved: may still be posting
    assert "pending request" in reply_text(inter)
    stale = (datetime.now(UTC) - 2 * requests.UNPOSTED_GRACE).isoformat()
    await bot.db.execute("UPDATE gender_requests SET created_at = ? WHERE id = ?", (stale, rid))
    inter = await make_request(bot, requester)
    assert "sent to the moderators" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.FAILED


def park_approvals(guild):
    """/archive #mod-approvals, then /setup: the old one (first, so a lookup by
    name alone would pick it) in Archive, a fresh live one; returns the old one."""
    parked = approvals(guild)
    parked.category = fake_category(names.ARCHIVE)
    parked.send.reset_mock()
    fresh = fake_channel(names.MOD_APPROVALS)
    fresh.send = AsyncMock(return_value=SimpleNamespace(id=777))
    fresh.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    guild.text_channels.append(fresh)
    return parked


async def test_requests_go_to_the_live_mod_approvals_not_an_archived_one(bot, guild, requester):
    await onboarded(bot.db)
    parked = park_approvals(guild)
    inter = await make_request(bot, requester)
    assert "sent to the moderators" in reply_text(inter)
    parked.send.assert_not_awaited()
    guild.text_channels[1].send.assert_awaited_once()
    assert (await pending_of(bot.db, 42)).message_id == 777


async def test_a_post_archived_with_its_channel_is_closed_not_denied(bot, guild, requester):
    """No moderator decided it: no denial DM, no cooldown; the new request
    goes to the live #mod-approvals."""
    rid = await pending_id(bot, requester)
    parked = park_approvals(guild)
    parked.fetch_message = AsyncMock(return_value=SimpleNamespace(id=555))  # still there
    inter = await make_request(bot, requester, "unspecified")
    assert "sent to the moderators" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.FAILED
    requester.send.assert_not_awaited()
    parked.send.assert_not_awaited()  # no denial note either
    new = await pending_of(bot.db, 42)
    assert new.requested == "unspecified" and new.message_id == 777


async def test_a_post_gone_from_live_and_archived_copies_is_still_a_denial(bot, guild, requester):
    rid = await pending_id(bot, requester)
    parked = park_approvals(guild)
    parked.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    inter = await make_request(bot, requester, "unspecified")
    assert "wait an hour" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    assert "denied" in requester.send.await_args.args[0]
    assert guild.text_channels[1].send.await_args.kwargs["embed"].title == (
        "Gender change request denied"
    )


# --- Deleting a request's post (a moderator's denial) -----------------------


def cog_for(bot, guild):
    bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 1 else None)
    return gr.GenderRequests(bot)


async def test_deleting_the_post_denies_the_request(bot, guild, requester):
    rid = await pending_id(bot, requester)
    cog = cog_for(bot, guild)
    await cog.on_raw_message_delete(cast(Any, SimpleNamespace(guild_id=1, message_id=555)))
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    assert "denied" in requester.send.await_args.args[0]
    assert_denial_note(guild, rid)
    inter = await make_request(bot, requester)
    assert "wait an hour" in reply_text(inter)  # the denial's cooldown


async def test_bulk_deleting_posts_denies_the_requests(bot, guild, requester):
    rid = await pending_id(bot, requester)
    cog = cog_for(bot, guild)
    payload = SimpleNamespace(guild_id=1, message_ids={123, 555})
    await cog.on_raw_bulk_message_delete(cast(Any, payload))
    assert (await request_of(bot.db, rid)).status == requests.DENIED


@pytest.mark.parametrize("payload", [{"guild_id": 1, "message_id": 123}, {"guild_id": None}])
async def test_other_deletions_are_ignored(bot, guild, requester, payload):
    rid = await pending_id(bot, requester)
    cog = cog_for(bot, guild)
    await cog.on_raw_message_delete(cast(Any, SimpleNamespace(**{"message_id": 555} | payload)))
    assert (await request_of(bot.db, rid)).status == requests.PENDING
    assert approvals(guild).send.await_count == 1  # just the request
    requester.send.assert_not_awaited()


async def test_deleting_a_handled_post_changes_nothing(bot, guild, requester, moderator):
    rid = await pending_id(bot, requester)
    await gr.handle_decision(interaction(bot, moderator, request_message(guild)), rid, True)
    requester.send.reset_mock()
    cog = cog_for(bot, guild)
    await cog.on_raw_message_delete(cast(Any, SimpleNamespace(guild_id=1, message_id=555)))
    assert (await request_of(bot.db, rid)).status == requests.APPROVED
    requester.send.assert_not_awaited()


async def test_a_deletion_is_denied_once(bot, guild, requester):
    """The delete event and the member's next /gender-request both see it."""
    rid = await pending_id(bot, requester)
    request = await request_of(bot.db, rid)
    await gr.deny_deleted(bot, guild, request)
    await gr.deny_deleted(bot, guild, request)
    assert approvals(guild).send.await_count == 2  # the request and one note
    requester.send.assert_awaited_once()


async def test_denial_note_failure_still_denies(bot, guild, requester):
    rid = await pending_id(bot, requester)
    approvals(guild).send.side_effect = discord.HTTPException(MagicMock(status=500), "boom")
    await gr.deny_deleted(bot, guild, await request_of(bot.db, rid))
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    assert "denied" in requester.send.await_args.args[0]


# --- "Approve anyway" ------------------------------------------------------


async def deleted_id(bot, guild, requester):
    rid = await pending_id(bot, requester)
    await gr.deny_deleted(bot, guild, await request_of(bot.db, rid))
    requester.send.reset_mock()
    return rid


def note_message(guild):
    return SimpleNamespace(embeds=[approvals(guild).send.await_args.kwargs["embed"]])


async def test_overrule_approves_like_the_approve_button(bot, guild, requester, moderator):
    rid = await deleted_id(bot, guild, requester)
    inter = interaction(bot, moderator, note_message(guild))
    await gr.handle_overrule(inter, rid)
    assert (await profile_of(bot.db, 42)).gender == "female"
    assert role_names(requester) == {R.female}
    req = await request_of(bot.db, rid)
    assert req.status == requests.APPROVED and req.handled_by == 9
    inter.response.defer.assert_awaited_once()
    edit = inter.edit_original_response.await_args.kwargs
    assert {f.name: f.value for f in edit["embed"].fields}["Approved by"] == "<@9>"
    assert [(i.label, i.disabled) for i in edit["view"].children] == [("Approve anyway", True)]
    assert "approved" in requester.send.await_args.args[0]


async def test_overrule_role_failure_is_reported(bot, guild, requester, moderator):
    rid = await deleted_id(bot, guild, requester)
    requester.add_roles.side_effect = discord.Forbidden(MagicMock(status=403), "hierarchy")
    inter = interaction(bot, moderator, note_message(guild))
    await gr.handle_overrule(inter, rid)
    assert (await profile_of(bot.db, 42)).gender == "female"
    assert "roles couldn't be changed" in inter.followup.send.await_args.args[0]


async def test_overrule_needs_a_moderator(bot, guild, requester):
    rid = await deleted_id(bot, guild, requester)
    inter = interaction(bot, fake_member(5, guild=guild))
    await gr.handle_overrule(inter, rid)
    assert "Only moderators" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.DENIED


async def test_moderator_cannot_overrule_own_request(bot, guild, requester):
    requester.guild_permissions = discord.Permissions(manage_guild=True)
    rid = await deleted_id(bot, guild, requester)
    inter = interaction(bot, requester, note_message(guild))
    await gr.handle_overrule(inter, rid)
    assert "Another moderator" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    assert (await profile_of(bot.db, 42)).gender == "male"


async def test_double_overrule_is_idempotent(bot, guild, requester, moderator):
    rid = await deleted_id(bot, guild, requester)
    await gr.handle_overrule(interaction(bot, moderator, note_message(guild)), rid)
    other = fake_member(10, guild=guild, roles=[fake_role(R.moderator)])
    second = interaction(bot, other, note_message(guild))
    await gr.handle_overrule(second, rid)
    assert "already approved" in reply_text(second)
    second.edit_original_response.assert_not_awaited()
    assert (await request_of(bot.db, rid)).handled_by == 9
    requester.send.assert_awaited_once()  # one "approved" DM


async def test_overrule_after_a_newer_request_is_refused(bot, guild, requester, moderator):
    rid = await deleted_id(bot, guild, requester)
    old = (datetime.now(UTC) - 2 * gr.REQUEST_COOLDOWN).isoformat()
    await bot.db.execute("UPDATE gender_requests SET created_at = ? WHERE id = ?", (old, rid))
    await make_request(bot, requester, "unspecified")
    inter = interaction(bot, moderator, note_message(guild))
    await gr.handle_overrule(inter, rid)
    assert "asked again since" in reply_text(inter)
    assert (await request_of(bot.db, rid)).status == requests.DENIED
    assert (await profile_of(bot.db, 42)).gender == "male"


async def test_overrule_of_a_purged_request(bot, guild, moderator):
    inter = interaction(bot, moderator)
    await gr.handle_overrule(inter, 999)
    assert "no longer exists" in reply_text(inter)


async def test_approval_for_an_exiled_member_gives_no_role(bot, guild, requester, moderator):
    """vezina-5p9: an exiled member regains no access; the profile still changes,
    and their roles follow it once they are let out (cogs.exile.release)."""
    from vezina.exile import store as exile_store

    rid = await pending_id(bot, requester)
    await exile_store.add(bot.db, 42, "", 9)
    inter = interaction(bot, moderator, request_message(guild))
    await gr.handle_decision(inter, rid, True)
    assert (await profile_of(bot.db, 42)).gender == "female"
    assert role_names(requester) == set()
    note = inter.followup.send.await_args.args[0]
    assert "exiled" in note


async def test_gender_request_has_a_per_member_cooldown():
    from discord import app_commands

    now = datetime.now(UTC)
    member = SimpleNamespace(user=SimpleNamespace(id=1), created_at=now)
    command: Any = gr.GenderRequests.gender_request
    assert all([await check(member) for check in command.checks])
    with pytest.raises(app_commands.CommandOnCooldown):
        for check in command.checks:
            await check(member)


# --- vezina-9nf.37: the member's reason is defanged ------------------------------


async def test_request_reason_links_are_not_clickable(bot, guild, requester):
    """The reason is posted under the bot's name in #mod-approvals, and
    slash-command text never passes the link filters: a masked link must not
    be clickable there."""
    await onboarded(bot.db)
    await make_request(bot, requester, reason="see [my proof](https://evil.example/x)")
    fields = {f.name: f.value for f in approvals(guild).send.await_args.kwargs["embed"].fields}
    assert fields["Reason"] == "see my proof (https\\[:\\]//evil\\[.\\]example/x)"


def test_a_defanged_reason_still_fits_an_embed_field():
    reason = "https://" + "a." * 240 + "com"  # 491 characters, ~1450 defanged
    assert len(gr.shown_reason(reason)) == gr.EMBED_FIELD_MAX
    request = SimpleNamespace(user_id=1, requested="female", reason="[x](https://evil.example)")
    fields = {f.name: f.value for f in gr.deleted_embed(cast(Any, request)).fields}
    assert fields["Reason"] == "x (https\\[:\\]//evil\\[.\\]example)"
    assert gr.shown_reason(None) == "(none given)"
