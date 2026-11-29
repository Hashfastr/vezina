"""Discord helpers shared by team moderation (/teammod, /team) and /skrum: who
holds a team's role, a team's category channels, overwrite targets for members
who left, and the #mod-reports log."""

from __future__ import annotations

import logging
from typing import Any

import discord

from vezina import names
from vezina.nhl.teams import Team
from vezina.services.text import NO_PINGS

log = logging.getLogger(__name__)


def holds_team(member: Any, team: Team) -> bool:
    return any(r.name == team.name for r in member.roles)


def team_channels(guild: Any, team: Team) -> list[Any]:
    """The team category followed by its channels; empty if the category is missing."""
    category = discord.utils.get(guild.categories, name=names.team_category(team))
    return [category, *category.channels] if category is not None else []


async def overwrite_target(bot: Any, guild: Any, user_id: int) -> Any:
    """Whom to edit a member overwrite for: the member, or (they left) their User.
    Discord keeps member overwrites after a leave, so a lifted mute must still be
    stripped or it applies again if they rejoin. None if the account is gone."""
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await bot.fetch_user(user_id)
    except discord.NotFound:
        return None


async def log_action(guild: Any, text: str) -> None:
    """Log a moderation action to #mod-reports, mentioning no one."""
    channel = discord.utils.get(guild.text_channels, name=names.MOD_REPORTS)
    if channel is None:
        log.warning("no #%s channel; team action not logged: %s", names.MOD_REPORTS, text)
        return
    await channel.send(text, allowed_mentions=NO_PINGS)
