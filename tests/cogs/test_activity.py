import logging
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest

from vezina.cogs import activity as cog_mod
from vezina.config import Config


def role(name):
    return SimpleNamespace(name=name)


def user(uid=7, name="fan"):
    return SimpleNamespace(id=uid, name=name)


@pytest.fixture
def cog():
    bot = SimpleNamespace(config=Config(), user=SimpleNamespace(id=1))
    return cog_mod.Activity(cast(Any, bot))


@pytest.fixture
def logged(caplog):
    caplog.set_level(logging.INFO, logger="vezina.activity")
    return lambda: [r.getMessage() for r in caplog.records if r.name == "vezina.activity"]


def interaction(data=None, kind=discord.InteractionType.application_command):
    return SimpleNamespace(
        user=user(), channel=SimpleNamespace(name="maple-leafs-general"), data=data, type=kind
    )


async def test_command_logged_with_options(cog, logged):
    data = {
        "options": [
            {"type": 1, "name": "backfill", "options": [{"name": "days", "value": 3}]},
        ]
    }
    command = SimpleNamespace(qualified_name="feed backfill")
    await cog.on_app_command_completion(cast(Any, interaction(data)), cast(Any, command))
    assert logged() == ["/feed backfill days=3 by fan (7) in #maple-leafs-general"]


async def test_private_commands_not_logged(cog, logged):
    data = {"options": [{"name": "message", "value": "anonymous"}]}
    command = SimpleNamespace(qualified_name="feedback")
    await cog.on_app_command_completion(cast(Any, interaction(data)), cast(Any, command))
    assert logged() == []


async def test_report_logged_without_whom_or_what(cog, logged):
    data = {"options": [{"name": "user", "value": "42"}, {"name": "message", "value": "rude"}]}
    command = SimpleNamespace(qualified_name="report")
    await cog.on_app_command_completion(cast(Any, interaction(data)), cast(Any, command))
    assert logged() == ["/report by fan (7) in #maple-leafs-general"]


def press(custom_id):
    return cast(Any, interaction({"custom_id": custom_id}, discord.InteractionType.component))


async def test_buttons_logged_commands_not_twice(cog, logged):
    await cog.on_interaction(press("mod:ban:3:42"))
    await cog.on_interaction(cast(Any, interaction({"name": "feed"})))
    assert logged() == ["pressed mod:ban:3:42 by fan (7) in #maple-leafs-general"]


@pytest.mark.parametrize(
    ("custom_id", "shown"),
    [
        ("onboarding:age:minor", "onboarding:age button"),
        ("onboarding:age:adult", "onboarding:age button"),
        ("onboarding:gender:female", "onboarding:gender button"),
        ("onboarding:gender:male", "onboarding:gender button"),
        ("onboarding:gender:unspecified", "onboarding:gender button"),
        ("teammod:vote:yes:12", "teammod:vote button"),
        ("teammod:vote:no:12", "teammod:vote button"),
        ("onboarding:start", "onboarding:start"),  # carries no answer
    ],
)
async def test_buttons_carrying_an_answer_are_redacted(cog, logged, custom_id, shown):
    await cog.on_interaction(press(custom_id))
    assert logged() == [f"pressed {shown} by fan (7) in #maple-leafs-general"]
    assert cog_mod.button_label(custom_id) == shown


async def test_role_changes_leave_out_age_and_gender(cog, logged):
    before = SimpleNamespace(roles=[role("@everyone"), role("Unverified")])
    after = SimpleNamespace(
        id=7,
        name="fan",
        roles=[role("@everyone"), role("Junior"), role("Female"), role("Toronto Maple Leafs")],
    )
    await cog.on_member_update(cast(Any, before), cast(Any, after))
    assert logged() == ["roles of fan (7): +Toronto Maple Leafs -Unverified"]
    only_private = SimpleNamespace(id=7, name="fan", roles=[*before.roles, role("Junior")])
    await cog.on_member_update(cast(Any, before), cast(Any, only_private))
    assert len(logged()) == 1  # nothing to say


async def test_members_and_channels(cog, logged):
    await cog.on_member_join(cast(Any, user()))
    await cog.on_member_remove(cast(Any, user()))
    await cog.on_member_ban(cast(Any, None), cast(Any, user(9, "spammer")))
    channel = SimpleNamespace(name="tor-at-mtl", category=SimpleNamespace(name="Live Games"))
    await cog.on_guild_channel_create(cast(Any, channel))
    await cog.on_guild_channel_delete(cast(Any, channel))
    assert logged() == [
        "member joined: fan (7)",
        "member left: fan (7)",
        "member banned: spammer (9)",
        "channel created: #tor-at-mtl in Live Games",
        "channel deleted: #tor-at-mtl",
    ]


async def test_only_the_bots_own_messages(cog, logged):
    channel = SimpleNamespace(name="standings")
    mine = SimpleNamespace(
        author=SimpleNamespace(id=1),
        guild=object(),
        channel=channel,
        content="",
        embeds=[discord.Embed(title="NHL Standings")],
        attachments=[],
    )
    theirs = SimpleNamespace(
        author=SimpleNamespace(id=7),
        guild=object(),
        channel=channel,
        content="hi",
        embeds=[],
        attachments=[],
    )
    await cog.on_message(cast(Any, mine))
    await cog.on_message(cast(Any, theirs))
    assert logged() == ["bot posted in #standings: [embed] NHL Standings"]


async def test_bot_dms_logged_without_recipient_or_text_at_debug_only(cog, logged, caplog):
    """/updates DMs every subscriber each game post: no INFO line per DM."""
    dm = SimpleNamespace(
        author=SimpleNamespace(id=1),
        guild=None,
        channel=SimpleNamespace(recipient=user(7, "fan")),
        content="Your gender change request was approved: Female.",
        embeds=[],
        attachments=[],
    )
    await cog.on_message(cast(Any, dm))
    assert logged() == []  # at INFO
    caplog.set_level(logging.DEBUG, logger="vezina.activity")
    await cog.on_message(cast(Any, dm))
    assert logged() == ["bot sent a DM"]


def test_message_preview_is_clipped():
    message = SimpleNamespace(content="x" * 200, embeds=[], attachments=[])
    assert len(cog_mod.message_preview(message)) == cog_mod.PREVIEW


def bot_post(channel, content="", embeds=(), attachments=()):
    return SimpleNamespace(
        author=SimpleNamespace(id=1),
        guild=object(),
        channel=channel,
        content=content,
        embeds=list(embeds),
        attachments=list(attachments),
    )


async def test_bot_posts_in_staff_channels_are_logged_without_their_text(cog, logged):
    """#mod-log quotes deleted messages and minor-role notes, #mod-reports and
    #mod-approvals members' reports and requests: journald keeps the channel and
    size only."""
    staff = SimpleNamespace(name="Staff")
    mod_log = SimpleNamespace(name="mod-log", category=staff)
    minor = "<t:1:t> 🔞 <@42>: minor role added by hand; kept across rejoins"
    deleted = "<t:1:t> 🗑️ <@43> in <#9>: Can someone help me"
    await cog.on_message(cast(Any, bot_post(mod_log, f"{minor}\n{deleted}")))
    reports = SimpleNamespace(name="mod-reports", category=None)  # outside Staff too
    await cog.on_message(cast(Any, bot_post(reports, embeds=[discord.Embed(title="Report")])))
    moderators = SimpleNamespace(name="moderators", category=staff)
    file = SimpleNamespace(filename="proposal-1.gif")
    await cog.on_message(cast(Any, bot_post(moderators, "note", attachments=[file, file])))
    thread = SimpleNamespace(name="case 12", parent=SimpleNamespace(name="mod-approvals"))
    await cog.on_message(cast(Any, bot_post(thread, "approve?")))
    lines = logged()
    assert lines == [
        f"bot posted in #mod-log ({len(minor) + len(deleted) + 1} chars)",
        "bot posted in #mod-reports (0 chars, 1 embed)",
        "bot posted in #moderators (4 chars, 2 files)",
        "bot posted in #case 12 (8 chars)",
    ]
    assert not any("<@42>" in line or "Can someone" in line for line in lines)
