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


async def test_private_command_options_left_out(cog, logged):
    data = {"options": [{"name": "gender", "value": "female"}]}
    command = SimpleNamespace(qualified_name="gender-request")
    await cog.on_app_command_completion(cast(Any, interaction(data)), cast(Any, command))
    assert logged() == ["/gender-request by fan (7) in #maple-leafs-general"]


async def test_buttons_logged_commands_not_twice(cog, logged):
    await cog.on_interaction(
        cast(Any, interaction({"custom_id": "mod:ban:3:42"}, discord.InteractionType.component))
    )
    await cog.on_interaction(cast(Any, interaction({"name": "feed"})))
    assert logged() == ["pressed mod:ban:3:42 by fan (7) in #maple-leafs-general"]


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
        channel=channel,
        content="",
        embeds=[discord.Embed(title="NHL Standings")],
        attachments=[],
    )
    theirs = SimpleNamespace(
        author=SimpleNamespace(id=7), channel=channel, content="hi", embeds=[], attachments=[]
    )
    await cog.on_message(cast(Any, mine))
    await cog.on_message(cast(Any, theirs))
    assert logged() == ["bot posted in #standings: [embed] NHL Standings"]


def test_message_preview_is_clipped():
    message = SimpleNamespace(content="x" * 200, embeds=[], attachments=[])
    assert len(cog_mod.message_preview(message)) == cog_mod.PREVIEW
