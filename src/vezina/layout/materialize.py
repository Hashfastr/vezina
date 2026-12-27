"""Turn the spec's abstract overwrites into discord.py ones for a real guild.

The spec (`layout.spec`) names roles by their configured names. Here those
names are resolved to guild roles. The moderator name stands for every
moderator role, always resolved by `permissions.moderator_roles` (by
`[roles] moderator_id`/`moderator_ids` when set), and each of them gets the
moderator's overwrite, so /setup, archiving and game archiving all grant
moderator access to the same roles.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord

from vezina.layout.spec import EVERYONE, Overwrites
from vezina.permissions import moderator_roles

if TYPE_CHECKING:
    from vezina.config import Config

log = logging.getLogger(__name__)

# discord.py's overwrite mapping type (its Mapping key is invariant, so a
# dict[Role, ...] isn't accepted where this is expected).
PermissionOverwrites = dict[
    discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
]
# {spec role name: the guild roles it stands for}: one role per name, but the
# moderator name stands for every moderator role.
SpecRoles = dict[str, list[discord.Role]]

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


def guild_roles(guild: discord.Guild, config: Config) -> SpecRoles:
    """{spec role name: guild roles}. The moderator name maps to every role
    `moderator_roles` resolves (never to a same-named lookalike when IDs are
    set); it is absent when none can be found. Any other name maps to the
    role of that name."""
    roles: SpecRoles = {r.name: [r] for r in guild.roles}
    roles[EVERYONE] = [guild.default_role]
    name = config.roles.moderator
    roles.pop(name, None)
    if moderators := moderator_roles(guild, config):
        roles[name] = moderators
    return roles


def to_permission_overwrites(mapping: Overwrites, roles: SpecRoles) -> PermissionOverwrites:
    """Abstract {role_name: (allow, deny)} -> discord overwrites, one for each
    guild role the name stands for. Unknown roles are skipped."""
    result: PermissionOverwrites = {}
    for name, (allow, deny) in mapping.items():
        targets = roles.get(name)
        if not targets:
            log.warning("overwrite references unknown role %r", name)
            continue
        flags = {f: True for f in allow} | {f: False for f in deny}
        for role in targets:
            result[role] = discord.PermissionOverwrite(**flags)
    return result


def materialize(
    mapping: Overwrites, roles: SpecRoles, bot_role: discord.Role | None
) -> PermissionOverwrites:
    """Role overwrites for a spec mapping, plus the bot's own role where needed."""
    result = to_permission_overwrites(mapping, roles)
    if bot_role is not None and mapping.get(EVERYONE, ((), ()))[1]:
        # @everyone is denied something here (hidden or read-only): without
        # Administrator the bot would be locked out too, so allow its own role.
        result[bot_role] = discord.PermissionOverwrite(**dict.fromkeys(BOT_CHANNEL_PERMS, True))
    return result
