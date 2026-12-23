"""/setup step: only moderators and admins may add Discord scheduled events.

Thin Discord layer over vezina.roles.events_lockdown: takes Create Events and
Manage Events from @everyone and every non-staff role, neutralizes channel and
category overwrites that allow them to anyone else, and checks the bot holds
both itself (it posts game events).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from vezina.modlog import record
from vezina.permissions import is_server_mod, moderator_role
from vezina.roles.events_lockdown import (
    EVENT_FLAGS,
    OverwriteInfo,
    RoleInfo,
    labels,
    manual_note,
    overwrites_to_clear,
    plan_roles,
    role_label,
    summary,
)

if TYPE_CHECKING:
    from vezina.bot import Vezina

REASON = "Vezina /setup: only moderators may add events"
BOT_NOTE = (
    "⚠️ Give the bot Create Events and Manage Events (Server Settings → Roles) "
    "so it can post game events."
)


def event_flags(perms: discord.Permissions) -> frozenset[str]:
    return frozenset(f for f in EVENT_FLAGS if getattr(perms, f))


def is_staff_role(role: Any, mod_role: Any, admin_name: str) -> bool:
    perms = role.permissions
    if perms.administrator or perms.manage_guild or role.name == admin_name:
        return True
    return mod_role is not None and role.id == mod_role.id


def role_info(role: Any, guild: Any, mod_role: Any, admin_name: str) -> RoleInfo:
    me = guild.me
    default = role.is_default()
    return RoleInfo(
        role.id,
        role.name,
        event_flags(role.permissions),
        staff=is_staff_role(role, mod_role, admin_name),
        # Server Booster and Twitch/YouTube subscriber roles are managed too, but people hold them
        bot=role.is_bot_managed(),
        editable=bool(default or me.top_role > role),
        held_by_bot=not default and any(r.id == role.id for r in me.roles),
    )


def exempt_target(target: Any, guild: Any, config: Any, mod_role: Any) -> bool:
    """Overwrites for staff roles, bot roles, the bot, other bots and server
    moderators keep their event permissions."""
    if isinstance(target, discord.Role):
        return target.is_bot_managed() or is_staff_role(target, mod_role, config.roles.admin)
    if is_uncached_role(target):  # a deleted role: clearing its overwrite is harmless
        return False
    if target.id == guild.me.id:
        return True
    member = target if isinstance(target, discord.Member) else guild.get_member(target.id)
    if member is None:  # not cached: clearing a moderator's redundant allow is harmless
        return False
    return bool(member.bot) or is_server_mod(member, config)


def is_uncached_role(target: Any) -> bool:
    return isinstance(target, discord.Object) and target.type is discord.Role


def target_mention(target: Any) -> str:
    if isinstance(target, discord.Role) or is_uncached_role(target):
        return f"<@&{target.id}>"
    return f"<@{target.id}>"


async def strip_roles(
    bot: Any, guild: discord.Guild, mod_role: Any
) -> tuple[dict[int, frozenset[str]], list[str]]:
    """Take the event permissions from every non-staff role. Returns (the
    flags taken, by role ID; notes for an admin)."""
    by_id = {r.id: r for r in guild.roles}
    admin_name = bot.config.roles.admin
    taken: dict[int, frozenset[str]] = {}
    notes: list[str] = []
    for strip in plan_roles(role_info(r, guild, mod_role, admin_name) for r in guild.roles):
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
            f"🗓️ /setup took {labels(strip.flags)} from {role_label(strip.name)}",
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


async def clear_overwrites(bot: Any, guild: discord.Guild, mod_role: Any) -> tuple[int, list[str]]:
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
                exempt_target(target, guild, config, mod_role),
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
                neutral.update(**dict.fromkeys(EVENT_FLAGS, None))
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
    mod_role = moderator_role(guild, bot.config)
    taken, role_notes = await strip_roles(bot, guild, mod_role)
    overwrites, overwrite_notes = await clear_overwrites(bot, guild, mod_role)
    lines = [summary(len(taken), overwrites), *role_notes, *overwrite_notes]
    if not bot_keeps_event_perms(guild, taken):
        lines.append(BOT_NOTE)
    return "\n".join(line for line in lines if line) or None


class EventPerms(commands.Cog):
    # after the layout gave the moderator role its event permissions
    setup_steps = ((24, events_lockdown_step),)  # run by /setup (cogs.setup)

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot


async def setup(bot: Vezina) -> None:
    await bot.add_cog(EventPerms(bot))
