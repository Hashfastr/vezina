"""Team moderator seats on the Discord side: granting, revoking and restoring
a team moderator's category overwrites (MOD_PERMS) and the cosmetic Team
Moderator role, also for members who left, were exiled (revoke_exiled, called
by cogs.exile and /debug wipe-user) or turned out to be minors. Elections and
appointments (cogs.teammods) and their rows (store) decide who holds a seat.
"""

from __future__ import annotations

import logging
from typing import Any

import discord

from vezina.exile import store as exile_store
from vezina.exile.locks import exile_lock
from vezina.nhl.teams import BY_ABBREV, TEAMS, Team
from vezina.teammods import store
from vezina.teammods.channels import team_channels
from vezina.teammods.mutes import set_member_overwrite

log = logging.getLogger(__name__)
REASON = "Vezina team moderator"
MOD_PERMS = ("manage_messages", "manage_threads")


def mod_overwrite(
    current: discord.PermissionOverwrite, grant: bool, fan_bound: bool = True
) -> discord.PermissionOverwrite:
    """A copy of `current` with the team-mod flags granted (True) or cleared (None).
    A cross-team grant (not `fan_bound`) also allows view_channel: the team
    category shows only to the team role (layout.spec), which they don't hold.
    Only view: posting comes from @everyone, so the read-only feed stays
    read-only. Every other case clears a view_channel allow (a deny is kept): a
    member allow beats the Exiled role's deny."""
    overwrite = discord.PermissionOverwrite.from_pair(*current.pair())
    overwrite.update(**dict.fromkeys(MOD_PERMS, True if grant else None))
    if grant and not fan_bound:
        overwrite.view_channel = True
    elif overwrite.view_channel:
        overwrite.view_channel = None
    return overwrite


async def set_mod_overwrites(
    guild: Any, team: Team, member: Any, grant: bool, fan_bound: bool = True
) -> None:
    """Grant or clear (see mod_overwrite) the team-mod flags for `member` across
    the category; channels already set that way are skipped."""
    for target in team_channels(guild, team):
        overwrite = mod_overwrite(target.overwrites_for(member), grant, fan_bound)
        await set_member_overwrite(
            target, member, None if overwrite.is_empty() else overwrite, REASON
        )


def team_mod_role(guild: Any, config: Any) -> Any:
    """The cosmetic Team Moderator role (created by /setup), or None."""
    return discord.utils.get(getattr(guild, "roles", []), name=config.roles.team_moderator)


async def sync_team_mod_role(db: Any, guild: Any, member: Any, config: Any) -> None:
    """Give `member` the Team Moderator role while they moderate any team and take it
    away once they moderate none. A no-op for a User who left the server."""
    role = team_mod_role(guild, config)
    if role is None or not hasattr(member, "add_roles") or guild.get_member(member.id) is None:
        return
    wanted = await store.is_any_team_mod(db, member.id)
    held = any(r.id == role.id for r in member.roles)
    try:
        if wanted and not held:
            await member.add_roles(role, reason=REASON)
        elif held and not wanted:
            await member.remove_roles(role, reason=REASON)
    except discord.HTTPException:
        log.exception("updating the Team Moderator role of %s failed", member.id)


async def grant_team_mod(
    bot: Any, guild: Any, member: Any, team: Team, fan_bound: bool = True
) -> bool:
    """Make `member` `team`'s moderator: the row (see store.TeamMod.fan_bound),
    category overwrites and role. False (nothing granted) for an exiled member: a
    member overwrite beats the Exiled role's deny. Under exile_lock, so an /exile
    landing meanwhile runs its revoke_exiled after this grant, not before."""
    async with exile_lock(member.id):
        if await exile_store.is_exiled(bot.db, member.id):
            log.warning("not making %s a %s moderator: exiled", member.id, team.abbrev)
            return False
        await store.add_team_mod(bot.db, member.id, team.abbrev, fan_bound)
        await sync_team_mod_role(bot.db, guild, member, bot.config)
        await set_mod_overwrites(guild, team, member, grant=True, fan_bound=fan_bound)
    return True


async def revoke_team_mod(bot: Any, guild: Any, user: Any, team: Team) -> bool:
    """Drop `user` as `team`'s moderator, clear their category overwrites and (if
    they moderate no other team) the Team Moderator role. `user` may be a Member
    or (for someone who left) a User. False if not a mod."""
    if not await store.remove_team_mod(bot.db, user.id, team.abbrev):
        return False
    await sync_team_mod_role(bot.db, guild, user, bot.config)
    try:
        await set_mod_overwrites(guild, team, user, grant=False)
    except discord.HTTPException:
        log.exception("clearing team-mod overwrites of %s for %s failed", user.id, team.abbrev)
    return True


async def clear_departed_overwrites(guild: Any, team: Team, user_id: int) -> None:
    """set_mod_overwrites(grant=False) by user ID, for someone who may not be in
    the server: set_permissions needs a Member/User, so each channel holding
    team-mod flags (or a view_channel allow) for them has its overwrites
    rewritten with the user addressed as a discord.Object."""
    gone = discord.Object(user_id, type=discord.User)
    for target in team_channels(guild, team):
        current = target.overwrites_for(gone)
        overwrite = mod_overwrite(current, grant=False)
        if overwrite == current:
            continue
        overwrites = {k: v for k, v in target.overwrites.items() if k.id != user_id}
        if not overwrite.is_empty():
            overwrites[gone] = overwrite
        await target.edit(overwrites=overwrites, reason=REASON)


async def revoke_departed_mods(bot: Any, guild: Any) -> int:
    """Revoke team mods who left the server while the bot was offline
    (on_member_remove never ran); otherwise a rejoin plus the team role would make
    them a mod again without an election. Skipped until the member list is
    complete, or mods who are present would be revoked."""
    if not getattr(guild, "chunked", False):
        return 0
    revoked = 0
    for mod in await store.all_team_mods(bot.db):
        if guild.get_member(mod.user_id) is not None:
            continue
        if not await store.remove_team_mod(bot.db, mod.user_id, mod.team):
            continue
        revoked += 1
        log.info("revoked %s as %s moderator: left the server", mod.user_id, mod.team)
        try:
            await clear_departed_overwrites(guild, BY_ABBREV[mod.team], mod.user_id)
        except discord.HTTPException:
            log.exception("clearing team-mod overwrites of %s for %s failed", mod.user_id, mod.team)
    return revoked


async def revoke_exiled(bot: Any, guild: Any, user_id: int) -> int:
    """Exile is absolute: drop `user_id` as moderator of every team, take the
    Team Moderator role, and clear the team-mod flags and view allow of their
    member overwrites in every team category, also where no row is left (an earlier clear failed):
    a member overwrite beats the Exiled role's deny. Returns how many teams they
    moderated."""
    revoked = 0
    for mod in await store.all_team_mods(bot.db):
        if mod.user_id == user_id and await store.remove_team_mod(bot.db, user_id, mod.team):
            revoked += 1
            log.info("revoked %s as %s moderator: exiled", user_id, mod.team)
    member = guild.get_member(user_id)
    if member is not None:
        await sync_team_mod_role(bot.db, guild, member, bot.config)
    for team in TEAMS:
        try:
            if member is not None:
                await set_mod_overwrites(guild, team, member, grant=False)
            else:
                await clear_departed_overwrites(guild, team, user_id)
        except discord.HTTPException:
            log.exception(
                "clearing team-mod overwrites of exiled %s for %s failed", user_id, team.abbrev
            )
    return revoked


async def is_minor(bot: Any, member: Any) -> bool:
    """Whether `member` holds the minor role or their profile says they're a
    minor (also a role a moderator added by hand: onboarding.store.mark_minor)."""
    if any(r.name == bot.config.roles.minor for r in member.roles):
        return True
    row = (await store.election_profiles(bot.db, [member.id])).get(member.id)
    return row is not None and bool(row["is_minor"])


async def revoke_minor_mods(bot: Any, guild: Any) -> int:
    """Unless minors may moderate (teammods.minors_can_moderate), revoke every
    team moderator in the server who is a minor (is_minor): one found out after
    their election or appointment, also while the bot was offline. Returns how
    many teams were revoked."""
    if bot.config.teammods.minors_can_moderate:
        return 0
    revoked = 0
    for mod in await store.all_team_mods(bot.db):
        member = guild.get_member(mod.user_id)
        if member is None or not await is_minor(bot, member):
            continue
        if await revoke_team_mod(bot, guild, member, BY_ABBREV[mod.team]):
            revoked += 1
            # never names the minor role, not even in the log
            log.info("revoked %s as %s moderator: no longer eligible", mod.user_id, mod.team)
    return revoked


async def restore_team_mod(bot: Any, guild: Any, member: Any, team: Team, fan_bound: bool) -> bool:
    """Re-apply a kept row's overwrites and role, under exile_lock: False (nothing
    applied) for a member exiled since /setup read the exile list."""
    async with exile_lock(member.id):
        if await exile_store.is_exiled(bot.db, member.id):
            return False
        await set_mod_overwrites(guild, team, member, grant=True, fan_bound=fan_bound)
        await sync_team_mod_role(bot.db, guild, member, bot.config)
    return True
