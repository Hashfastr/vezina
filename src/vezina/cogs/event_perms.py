"""Only moderators and admins may add Discord scheduled events.

Thin Discord layer over vezina.roles.events_lockdown. Staff roles are every
moderator role (`permissions.moderator_roles`), the admin role and roles with
Administrator or Manage Server. The /setup step takes Create Events and Manage
Events from @everyone and every non-staff role but the bot's own, neutralizes
channel and category overwrites that allow them to anyone else, and checks
the bot holds both itself (it posts game events). An
event created by anyone but the bot or a server moderator (another bot
included) is deleted as it appears, so a permission given back by hand later
doesn't reopen the door.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from vezina.modlog import record
from vezina.modlog.format import one_line
from vezina.permissions import is_server_mod, moderator_roles, permission_labels
from vezina.roles.events_lockdown import (
    EVENT_FLAGS,
    OverwriteInfo,
    RoleInfo,
    event_verdict,
    manual_note,
    overwrites_to_clear,
    plan_roles,
    role_label,
    summary,
)
from vezina.services.defang import defang_links

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /setup: only moderators may add events"
EVENT_REASON = "Vezina: only moderators may add events"
BOT_NOTE = (
    "⚠️ Give the bot Create Events and Manage Events (Server Settings → Roles) "
    "so it can post game events."
)


def event_flags(perms: discord.Permissions) -> frozenset[str]:
    return frozenset(f for f in EVENT_FLAGS if getattr(perms, f))


def is_staff_role(role: Any, mod_roles: Sequence[Any], admin_name: str) -> bool:
    """Administrator or Manage Server, the admin role, or one of `mod_roles`."""
    perms = role.permissions
    if perms.administrator or perms.manage_guild or role.name == admin_name:
        return True
    return any(role.id == mod.id for mod in mod_roles)


def role_info(role: Any, guild: Any, mod_roles: Sequence[Any], admin_name: str) -> RoleInfo:
    me = guild.me
    default = role.is_default()
    return RoleInfo(
        role.id,
        role.name,
        event_flags(role.permissions),
        staff=is_staff_role(role, mod_roles, admin_name),
        own=is_own_role(role, me),
        editable=bool(default or me.top_role > role),
        held_by_bot=not default and any(r.id == role.id for r in me.roles),
    )


def is_own_role(role: Any, me: Any) -> bool:
    """The bot's own integration role (other bots' roles are stripped too)."""
    return role.is_bot_managed() and getattr(role.tags, "bot_id", None) == me.id


def exempt_target(target: Any, guild: Any, config: Any, mod_roles: Sequence[Any]) -> bool:
    """Overwrites for staff roles, the bot's own role, the bot and server
    moderators keep their event permissions (other bots' don't)."""
    if isinstance(target, discord.Role):
        return is_own_role(target, guild.me) or is_staff_role(target, mod_roles, config.roles.admin)
    if is_uncached_role(target):  # a deleted role: clearing its overwrite is harmless
        return False
    if target.id == guild.me.id:
        return True
    member = target if isinstance(target, discord.Member) else guild.get_member(target.id)
    if member is None:  # not cached: clearing a moderator's redundant allow is harmless
        return False
    return creator_is_staff(member, config, mod_roles)


def creator_is_staff(member: Any, config: Any, mod_roles: Sequence[Any]) -> bool:
    """A server moderator, or someone holding a staff role (the admin role)."""
    if is_server_mod(member, config):
        return True
    return any(is_staff_role(r, mod_roles, config.roles.admin) for r in member.roles)


def is_uncached_role(target: Any) -> bool:
    return isinstance(target, discord.Object) and target.type is discord.Role


def target_mention(target: Any) -> str:
    if isinstance(target, discord.Role) or is_uncached_role(target):
        return f"<@&{target.id}>"
    return f"<@{target.id}>"


async def strip_roles(
    bot: Any, guild: discord.Guild, mod_roles: Sequence[Any]
) -> tuple[dict[int, frozenset[str]], list[str]]:
    """Take the event permissions from every non-staff role. Returns (the
    flags taken, by role ID; notes for an admin)."""
    by_id = {r.id: r for r in guild.roles}
    admin_name = bot.config.roles.admin
    taken: dict[int, frozenset[str]] = {}
    notes: list[str] = []
    for strip in plan_roles(role_info(r, guild, mod_roles, admin_name) for r in guild.roles):
        if strip.blocker:
            notes.append(manual_note(strip, strip.blocker))
            continue
        role = by_id[strip.id]
        perms = discord.Permissions(role.permissions.value)
        perms.update(**dict.fromkeys(strip.flags, False))
        try:
            await role.edit(permissions=perms, reason=REASON)
        except discord.HTTPException as exc:
            notes.append(manual_note(strip, f"Discord refused the bot: {exc.text or exc}"))
            continue
        taken[strip.id] = strip.flags
        record(
            bot,
            "events_lockdown",
            f"🗓️ /setup took {permission_labels(strip.flags)} from {role_label(strip.name)}",
            role_id=strip.id,
            flags=sorted(strip.flags),
        )
    return taken, notes


def bot_keeps_event_perms(guild: Any, taken: dict[int, frozenset[str]]) -> bool:
    """Whether the bot still holds both event permissions once ``taken`` is
    gone, whether or not the role cache has caught up with this step's edits."""
    me = guild.me
    if me.guild_permissions.administrator:
        return True
    held = {r.id: r for r in (guild.default_role, *me.roles)}
    left = set()
    for role in held.values():
        left |= event_flags(role.permissions) - taken.get(role.id, frozenset())
    return left >= set(EVENT_FLAGS)


async def clear_overwrites(
    bot: Any, guild: discord.Guild, mod_roles: Sequence[Any]
) -> tuple[int, list[str]]:
    """Set Create/Manage Events back to neutral in every channel and category
    overwrite that allows them to a non-staff role or member; the rest of each
    overwrite is kept. Returns (overwrites changed, notes for an admin)."""
    config = bot.config
    cleared = 0
    failed: list[str] = []
    for channel in guild.channels:
        current = dict(channel.overwrites)
        infos = [
            OverwriteInfo(
                target.id,
                event_flags(ow.pair()[0]),
                exempt_target(target, guild, config, mod_roles),
            )
            for target, ow in current.items()
        ]
        clear = set(overwrites_to_clear(infos))
        if not clear:
            continue
        updated = dict(current)
        who: list[str] = []
        for target, ow in current.items():
            if target.id in clear:
                who.append(target_mention(target))
                allow, deny = ow.pair()
                neutral = discord.PermissionOverwrite.from_pair(allow, deny)
                # only the allows go: a deny of the other flag is kept
                neutral.update(**dict.fromkeys(event_flags(allow), None))
                updated[target] = neutral
        try:
            await channel.edit(overwrites=updated, reason=REASON)
        except discord.HTTPException as exc:
            failed.append(f"#{channel.name} ({exc.text or exc})")
            continue
        cleared += len(clear)
        record(
            bot,
            "events_lockdown",
            f"🗓️ /setup cleared Create/Manage Events overwrites in #{channel.name} "
            f"for {', '.join(who)}",
            channel_id=channel.id,
            target_ids=sorted(clear),
        )
    notes = []
    if failed:
        notes.append(
            "⚠️ Couldn't clear Create/Manage Events overwrites (give the bot Manage "
            f"Permissions there, or do it yourself): {', '.join(failed)[:1500]}"
        )
    return cleared, notes


async def events_lockdown_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: only moderators and admins may add scheduled events."""
    mod_roles = moderator_roles(guild, bot.config)
    taken, role_notes = await strip_roles(bot, guild, mod_roles)
    overwrites, overwrite_notes = await clear_overwrites(bot, guild, mod_roles)
    lines = [summary(len(taken), overwrites), *role_notes, *overwrite_notes]
    if not bot_keeps_event_perms(guild, taken):
        lines.append(BOT_NOTE)
    return "\n".join(line for line in lines if line) or None


class EventPerms(commands.Cog):
    # after the layout gave the moderator roles their event permissions
    setup_steps = ((24, events_lockdown_step),)  # run by /setup (cogs.setup)

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_scheduled_event_create(self, event: discord.ScheduledEvent) -> None:
        """Delete an event created by anyone but the bot or a server moderator."""
        guild = event.guild
        if guild is None or guild.me is None:
            return
        staff = await self.creator_staff(guild, event.creator_id)
        verdict = event_verdict(event.creator_id, guild.me.id, staff)
        if verdict == "keep":
            return
        if verdict == "unknown":
            log.warning(
                "scheduled event %s (%r): creator %s unknown; left alone",
                event.id,
                event.name,
                event.creator_id,
            )
            return
        creator = f"<@{event.creator_id}>"
        # member-written: a link in the name must not be clickable in #mod-log
        shown = defang_links(one_line(event.name or "", 100))
        try:
            await event.delete(reason=EVENT_REASON)
        except discord.NotFound:
            return
        except discord.HTTPException as exc:
            log.warning("scheduled event %s by %s not deleted: %s", event.id, creator, exc)
            record(
                self.bot,
                "event_removal_failed",
                f"⚠️ Couldn't delete event “{shown}” by {creator} "
                f"({exc.text or exc}): give the bot Manage Events",
                event_id=event.id,
                creator_id=event.creator_id,
            )
            return
        record(
            self.bot,
            "event_removed",
            f"🗓️ Deleted event “{shown}” by {creator}: only moderators may add events",
            event_id=event.id,
            creator_id=event.creator_id,
            name=event.name,
        )

    async def creator_staff(self, guild: discord.Guild, creator_id: int | None) -> bool | None:
        """Whether the event's creator is staff; None when unknown (no creator
        given, or Discord couldn't say). Someone no longer in the server isn't."""
        if creator_id is None or creator_id == guild.me.id:
            return None
        member = guild.get_member(creator_id)
        if member is None:
            try:
                member = await guild.fetch_member(creator_id)
            except discord.NotFound:
                return False
            except discord.HTTPException:
                return None
        config = self.bot.config
        return creator_is_staff(member, config, moderator_roles(guild, config))


async def setup(bot: Vezina) -> None:
    await bot.add_cog(EventPerms(bot))
