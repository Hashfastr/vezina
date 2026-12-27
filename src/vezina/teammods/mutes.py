"""Decisions for team-scoped mutes: which permissions a mute denies, how
it merges into an existing member overwrite, who may mute whom, and which
mutes have expired; plus set_member_overwrite, the one Discord call they share
with /skrum and team-moderator grants, and set_mute_overwrite, a mute's denies
on one channel or category (team mutes and /skrum). The rest of the Discord
side lives in vezina.cogs.team_actions and vezina.teammods.channels.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

import discord

from vezina.teammods.store import TeamMute

TEXT_FLAGS = (
    "send_messages",
    "add_reactions",
    "create_public_threads",
    "create_private_threads",
    "send_messages_in_threads",
)
VOICE_FLAGS = ("speak", "connect")
# a mute denies VOICE_FLAGS too in these (a category passes them on to its voice channels)
MUTE_VOICE_TYPES = (discord.CategoryChannel, discord.VoiceChannel, discord.StageChannel)


def mute_flags(voice: bool = False) -> tuple[str, ...]:
    """Permissions a mute denies; `voice` adds speak/connect (voice channels, categories)."""
    return TEXT_FLAGS + VOICE_FLAGS if voice else TEXT_FLAGS


def _copy(existing: discord.PermissionOverwrite | None) -> discord.PermissionOverwrite:
    if existing is None:
        return discord.PermissionOverwrite()
    return discord.PermissionOverwrite.from_pair(*existing.pair())


def merge_overwrite(
    existing: discord.PermissionOverwrite | None, deny_flags: Iterable[str]
) -> discord.PermissionOverwrite:
    """A copy of `existing` with `deny_flags` denied and every other flag kept."""
    merged = _copy(existing)
    merged.update(**dict.fromkeys(deny_flags, False))
    return merged


def strip_overwrite(
    existing: discord.PermissionOverwrite | None, flags: Iterable[str]
) -> discord.PermissionOverwrite | None:
    """A copy of `existing` with `flags` cleared; None if nothing is left."""
    stripped = _copy(existing)
    stripped.update(**dict.fromkeys(flags, None))
    return None if stripped.is_empty() else stripped


async def set_member_overwrite(
    target: Any, member: Any, overwrite: discord.PermissionOverwrite | None, reason: str
) -> bool:
    """Set `member`'s overwrite on `target` (None removes it) unless it is already
    in place (e.g. /setup restoring what it kept). Returns whether Discord was called."""
    if (overwrite or discord.PermissionOverwrite()) == target.overwrites_for(member):
        return False
    await target.set_permissions(member, overwrite=overwrite, reason=reason)
    return True


async def set_mute_overwrite(target: Any, member: Any, muted: bool, reason: str) -> None:
    """Add (True) or remove (False) the mute denies for `member` on `target`, a
    channel or category, keeping their other overwrite flags."""
    flags = mute_flags(voice=isinstance(target, MUTE_VOICE_TYPES))
    current = target.overwrites_for(member)
    overwrite = merge_overwrite(current, flags) if muted else strip_overwrite(current, flags)
    await set_member_overwrite(target, member, overwrite, reason)


def can_act(
    invoker_is_team_mod: bool,
    invoker_is_server_mod: bool,
    *,
    target_is_self: bool = False,
    target_is_bot: bool = False,
    target_is_server_mod: bool = False,
    target_is_team_mod: bool = False,
) -> str | None:
    """Why the invoker may not act on the target, or None if allowed."""
    if not (invoker_is_team_mod or invoker_is_server_mod):
        return "Only this team's moderators or server moderators can do that."
    if target_is_self:
        return "You can't do that to yourself."
    if target_is_bot:
        return "Bots can't be muted."
    if target_is_server_mod:
        return "Server moderators can't be muted by team moderators."
    if target_is_team_mod and not invoker_is_server_mod:
        return "Team moderators can't mute each other; ask a server moderator."
    return None


def due_mutes(rows: Iterable[TeamMute], now: datetime) -> list[TeamMute]:
    """Mutes whose expiry is at or before `now`."""
    return [m for m in rows if datetime.fromisoformat(m.expires_at) <= now]
