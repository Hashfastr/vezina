from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina.teammods.mutes import (
    can_act,
    due_mutes,
    merge_overwrite,
    mute_flags,
    set_member_overwrite,
    set_mute_overwrite,
    strip_overwrite,
)
from vezina.teammods.store import TeamMute

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_mute_flags():
    assert "send_messages" in mute_flags()
    assert "speak" not in mute_flags()
    assert {"speak", "connect"} <= set(mute_flags(voice=True))


def test_merge_keeps_other_flags_and_does_not_mutate():
    existing = discord.PermissionOverwrite(manage_messages=True, send_messages=True)
    merged = merge_overwrite(existing, mute_flags())
    assert merged.manage_messages is True
    assert merged.send_messages is False and merged.add_reactions is False
    assert existing.send_messages is True


def test_merge_from_none():
    merged = merge_overwrite(None, ("send_messages",))
    assert merged == discord.PermissionOverwrite(send_messages=False)


def test_strip():
    muted = merge_overwrite(discord.PermissionOverwrite(manage_messages=True), mute_flags())
    assert strip_overwrite(muted, mute_flags()) == discord.PermissionOverwrite(manage_messages=True)
    assert strip_overwrite(merge_overwrite(None, mute_flags()), mute_flags()) is None
    assert strip_overwrite(None, mute_flags()) is None


@pytest.mark.parametrize(
    ("team_mod", "server_mod", "target", "allowed"),
    [
        (False, False, {}, False),
        (True, False, {}, True),
        (False, True, {}, True),
        (True, False, {"target_is_self": True}, False),
        (True, False, {"target_is_bot": True}, False),
        (False, True, {"target_is_bot": True}, False),
        (True, False, {"target_is_server_mod": True}, False),
        (False, True, {"target_is_server_mod": True}, False),
        (True, False, {"target_is_team_mod": True}, False),
        (False, True, {"target_is_team_mod": True}, True),
    ],
)
def test_can_act(team_mod, server_mod, target, allowed):
    assert (can_act(team_mod, server_mod, **target) is None) is allowed


def test_due_mutes():
    early = TeamMute("TOR", 1, (NOW - timedelta(minutes=1)).isoformat())
    exact = TeamMute("TOR", 2, NOW.isoformat())
    later = TeamMute("TOR", 3, (NOW + timedelta(minutes=1)).isoformat())
    assert due_mutes([early, exact, later], NOW) == [early, exact]


class Target:
    def __init__(self, overwrite=None):
        self.current = overwrite or discord.PermissionOverwrite()
        self.set_permissions = AsyncMock()

    def overwrites_for(self, member):
        return self.current


async def test_set_member_overwrite_skips_no_ops():
    who = SimpleNamespace(id=1)
    muted = discord.PermissionOverwrite(send_messages=False)
    same = Target(discord.PermissionOverwrite(send_messages=False))
    assert not await set_member_overwrite(same, who, muted, "r")
    empty = Target()
    assert not await set_member_overwrite(empty, who, None, "r")  # nothing to remove
    same.set_permissions.assert_not_awaited()
    empty.set_permissions.assert_not_awaited()
    assert await set_member_overwrite(empty, who, muted, "r")
    empty.set_permissions.assert_awaited_once_with(who, overwrite=muted, reason="r")
    assert await set_member_overwrite(same, who, None, "r")
    same.set_permissions.assert_awaited_once_with(who, overwrite=None, reason="r")


@pytest.mark.parametrize(
    ("kind", "voice"),
    [
        (discord.TextChannel, False),
        (discord.VoiceChannel, True),
        (discord.StageChannel, True),
        (discord.CategoryChannel, True),  # passed on to its voice channels
    ],
)
async def test_set_mute_overwrite_denies_voice_where_it_applies(kind, voice):
    target = MagicMock(spec=kind)
    target.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=True)
    target.set_permissions = AsyncMock()
    member = SimpleNamespace(id=2)
    await set_mute_overwrite(target, member, True, "why")
    kwargs = target.set_permissions.await_args.kwargs
    overwrite = kwargs["overwrite"]
    assert kwargs["reason"] == "why"
    assert overwrite.view_channel is True and overwrite.send_messages is False
    assert (overwrite.speak is False) is voice and (overwrite.connect is False) is voice
    target.overwrites_for.return_value = overwrite
    await set_mute_overwrite(target, member, False, "why")  # lifted: the rest stays
    assert target.set_permissions.await_args.kwargs["overwrite"] == discord.PermissionOverwrite(
        view_channel=True
    )
