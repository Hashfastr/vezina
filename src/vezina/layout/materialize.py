"""Turn the spec's abstract overwrites into discord.py ones for a real guild.

The spec (`layout.spec`) names roles by their configured names. Here those
names are resolved to guild roles, with the moderator role always resolved by
`permissions.moderator_role` (by `[roles] moderator_id` when set), so /setup,
/archive and game archiving all grant moderator access to the same role.
"""

from __future__ import annotations

import logging
from typing import Any

import discord

from vezina.layout.spec import EVERYONE, Overwrites
from vezina.permissions import moderator_role

log = logging.getLogger(__name__)

# discord.py's overwrite mapping type (its Mapping key is invariant, so a
# dict[Role, ...] isn't accepted where this is expected).
PermissionOverwrites = dict[
    discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
]

# Allowed for the bot's own role where the spec denies @everyone something.
BOT_CHANNEL_PERMS = (
    "view_channel",
    "send_messages",
    "read_message_history",
    "embed_links",
    "attach_files",
    "add_reactions",
    "manage_messages",
    "manage_webhooks",
    "manage_channels",
    "connect",
)
# Not manage_permissions: Discord lets only an Administrator grant it in an
# overwrite (403 Missing Permissions otherwise), and the bot's server-wide
# Manage Roles already lets it edit overwrites.


def granted_flags(perms: discord.Permissions) -> frozenset[str]:
    """Every flag name `perms` grants, aliases included (iterating Permissions
    yields only canonical names: read_messages, never the spec's view_channel)."""
    return frozenset(flag for flag in discord.Permissions.VALID_FLAGS if getattr(perms, flag))


def bot_flags(guild: discord.Guild) -> frozenset[str] | None:
    """The server-wide permissions the bot holds (None: Administrator, so all):
    the only ones Discord lets it grant to a role or set in an overwrite."""
    me = guild.me.guild_permissions
    return None if me.administrator else granted_flags(me)


def guild_roles(guild: discord.Guild, config: Any) -> dict[str, discord.Role]:
    """{spec role name: guild role}. The moderator name maps to the role
    `moderator_role` resolves (never to a same-named lookalike); it is absent
    when that role can't be found."""
    roles: dict[str, discord.Role] = {r.name: r for r in guild.roles}
    roles[EVERYONE] = guild.default_role
    name = config.roles.moderator
    roles.pop(name, None)
    moderator = moderator_role(guild, config)
    if moderator is not None:
        roles[name] = moderator
    return roles


def to_permission_overwrites(
    mapping: Overwrites, roles: dict[str, discord.Role]
) -> PermissionOverwrites:
    """Abstract {role_name: (allow, deny)} -> discord overwrites. Unknown roles are skipped."""
    result: PermissionOverwrites = {}
    for name, (allow, deny) in mapping.items():
        role = roles.get(name)
        if role is None:
            log.warning("overwrite references unknown role %r", name)
            continue
        flags = {f: True for f in allow} | {f: False for f in deny}
        result[role] = discord.PermissionOverwrite(**flags)
    return result


def materialize(
    mapping: Overwrites, roles: dict[str, discord.Role], bot_role: discord.Role | None
) -> PermissionOverwrites:
    """Role overwrites for a spec mapping, plus the bot's own role where needed."""
    result = to_permission_overwrites(mapping, roles)
    if bot_role is not None and mapping.get(EVERYONE, ((), ()))[1]:
        # @everyone is denied something here (hidden or read-only): without
        # Administrator the bot would be locked out too, so allow its own role.
        result[bot_role] = discord.PermissionOverwrite(**dict.fromkeys(BOT_CHANNEL_PERMS, True))
    return result
