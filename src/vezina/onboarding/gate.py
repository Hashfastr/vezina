"""Letting a member in, on the Discord side: Unverified for anyone who hasn't
finished onboarding (send_to_onboarding, retried with backoff), their
completion roles for anyone who has (restore_member), decided on join by
admit. Shared by cogs.onboarding, cogs.exile (a release lets them back in)
and cogs.debug (/debug wipe-user sends them back to the start).

No role while Discord's own gates are open (`awaiting_discord`: Member.pending,
the server's rules screening not yet accepted). A member holding any role is
exempt from the server's verification level (phone, account age), and a role
added while they are pending completes their screening for them, so a role
given at join would let them skip both. They are admitted (Unverified, or a
returning member's roles) once Discord clears them (cogs.onboarding
on_member_update); every sweep skips them meanwhile.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import discord

from vezina.exile import store as exile_store
from vezina.nhl import teams
from vezina.onboarding import store
from vezina.onboarding.flow import Profile, RoleChange, completion_roles, is_onboarded
from vezina.onboarding.locks import member_lock
from vezina.permissions import granted_summary, grants_permissions
from vezina.services.members import change_roles

log = logging.getLogger(__name__)
REASON = "Vezina onboarding"


def privileged_team_add(member: discord.Member, role: discord.Role) -> bool:
    """Whether `role` is a team role granting permissions (grants_permissions),
    so it must not be handed to `member`: logged. Checks the very role
    apply_roles would add: role names aren't unique."""
    if role.name not in teams.BY_NAME or not grants_permissions(role):
        return False
    _, what = granted_summary(role.permissions)
    log.warning(
        "not giving team role %r to %s: it grants %s; run /setup", role.name, member.id, what
    )
    return True


async def apply_roles(
    member: discord.Member, change: RoleChange, also_remove: Sequence[discord.Role] = ()
) -> bool:
    """Add/remove roles by name, skipping roles the guild lacks and team roles
    that grant permissions (change_roles skips the no-ops); `also_remove` (role
    objects) go in the same request. Returns whether any role changed."""
    by_name = {r.name: r for r in member.guild.roles}
    for name in (*change.add, *change.remove):
        if name not in by_name:
            log.warning("onboarding role %r does not exist; run /setup", name)
    add = [by_name[n] for n in change.add if n in by_name]
    add = [r for r in add if not privileged_team_add(member, r)]
    remove = [by_name[n] for n in change.remove if n in by_name]
    return await change_roles(member, add, [*remove, *also_remove], reason=REASON)


async def restore_member(
    bot: Any, member: discord.Member, profile: Profile, also_remove: Sequence[discord.Role] = ()
) -> bool:
    """Re-apply a finished profile's completion roles (minor role, gender, team;
    no Unverified), taking `also_remove` off in the same request. Returns
    whether any role changed; raises HTTPException."""
    return await apply_roles(member, completion_roles(profile, bot.config.roles), also_remove)


# seconds between retries of a failed Unverified add on join; after the last,
# the periodic gate sweep (cogs.onboarding.GATE_SWEEP_MINUTES) takes over
UNVERIFIED_RETRY_DELAYS = (5.0, 30.0, 120.0)


def awaiting_discord(member: discord.Member) -> bool:
    """Whether Discord still holds `member` at its own gates: the server's rules
    screening not yet accepted (Member.pending; always False on a server without
    screening). The bot gives them no role until it clears: see the module doc."""
    return bool(getattr(member, "pending", False))


async def still_ungated(bot: Any, member: discord.Member) -> bool:
    """Whether an Unverified add (a retry, or the gate sweep's) still applies:
    the member is still here, past Discord's own gates (awaiting_discord), not
    exiled (cogs.exile owns their roles) and hasn't finished onboarding. Called
    under member_lock before adding it."""
    current = member.guild.get_member(member.id)
    if current is None or awaiting_discord(current):
        return False
    if await exile_store.is_exiled(bot.db, member.id):
        return False
    return not await store.has_onboarded(bot.db, member.id)


async def send_to_onboarding(
    bot: Any,
    member: discord.Member,
    retry_delays: Sequence[float] = (),
    also_remove: Sequence[discord.Role] = (),
) -> bool:
    """Give `member` Unverified (and take `also_remove` off in the same
    request); on failure wait each of `retry_delays` in turn and try again
    while still_ungated. Returns whether it was applied."""
    unverified = RoleChange(add=(bot.config.roles.unverified,))
    for attempt, delay in enumerate((0.0, *retry_delays)):
        if attempt:
            if not await still_ungated(bot, member):
                return False
            await asyncio.sleep(delay)
        async with member_lock(member.id):  # see current_screen
            if attempt and not await still_ungated(bot, member):
                return False
            try:
                await apply_roles(member, unverified, also_remove)
                return True
            except discord.HTTPException:
                log.exception(
                    "could not send %s to onboarding (attempt %d)", member.id, attempt + 1
                )
    return False  # the gate sweep retries


async def admit(
    bot: Any,
    member: discord.Member,
    retry_delays: Sequence[float] = (),
    also_remove: Sequence[discord.Role] = (),
) -> bool:
    """A member joined while the bot is online. One who finished onboarding before
    (a rejoin within the retention period) gets their completion roles back, as
    restore_onboarded does for rejoins while offline; anyone else, or a rejoiner
    whose roles can't be restored, gets Unverified (see send_to_onboarding) and
    the "Get started" flow, which restores a finished profile's roles on its
    first click. The privacy cog's on_member_join clears the profile's left_at
    marker. Exiled members are left to cogs.exile: any role here would show
    them channels. `also_remove` (role objects) are taken off in the same
    request (cogs.exile.release: Exiled). A member Discord still holds at its
    own gates (awaiting_discord) gets nothing yet: cogs.onboarding admits them
    when that clears. Returns False if their roles couldn't be changed
    (logged)."""
    if await exile_store.is_exiled(bot.db, member.id):
        return True
    if awaiting_discord(member):
        log.info("%s joined; waiting for Discord's rules screening before any role", member.id)
        return True
    profile = await store.get_profile(bot.db, member.id)
    if is_onboarded(profile):
        assert profile is not None
        try:
            await restore_member(bot, member, profile, also_remove)
            return True
        except discord.HTTPException:  # roles left unnamed: the minor role is private
            log.exception("could not restore the onboarding roles of %s on rejoin", member.id)
    await store.ensure_profile(bot.db, member.id)
    return await send_to_onboarding(bot, member, retry_delays, also_remove)
