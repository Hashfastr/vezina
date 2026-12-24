"""Who may do what: one definition for every feature.

Tiers, each with the Discord permission that makes its commands visible
(`default_permissions` on every top-level command; Discord hides a command
from members lacking it):

- Admin (ADMIN, Administrator): /setup, bans and other permanent decisions.
- Moderator (MODERATOR, Manage Server): running the server: feeds, refreshes,
  archiving, simulations, team-moderator appointments. A server moderator has
  Administrator or Manage Server, or holds a moderator role (/setup grants
  every one Manage Messages and Create/Manage Events, and reports a missing
  Manage Server, which the bot can't grant: it doesn't hold it).
- Team moderator (TEAM_MODERATOR, Manage Messages): their team's category,
  where they hold a Manage Messages overwrite (cogs.teammods.MOD_PERMS), so
  /team and /teamgif only show there.

Visibility is a convenience: every command still checks its tier when run.

Moderator roles: set `[roles] moderator_id` (the main one) and `moderator_ids`
(any others) to match them by ID: role names aren't unique, so anyone able to
create roles could otherwise mint a "Moderator". Every one of them is a
moderator everywhere (`moderator_roles`): commands, channel access, archives,
events, the role order, report pings. Without IDs the role is matched by
`[roles] moderator` (its name).
"""

from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

ADMIN = discord.Permissions(administrator=True)
MODERATOR = discord.Permissions(manage_guild=True)
TEAM_MODERATOR = discord.Permissions(manage_messages=True)
# /setup gives every moderator role these (Manage Messages also shows the team-moderator
# commands; Timeout Members is needed for the mute buttons on reports; Create/Manage
# Events because only staff may add scheduled events, see cogs.event_perms). The bot
# can't grant Manage Server, which it doesn't hold: /setup asks an admin to add it.
MODERATOR_ROLE_PERMS = (
    "manage_guild",
    "manage_messages",
    "moderate_members",
    "create_events",
    "manage_events",
)
NOT_MODERATOR = "Only server moderators can do that."
NOT_ADMIN = "Only administrators can do that."


def has_moderator_role(member: Any, config: Any) -> bool:
    """Whether `member` holds any moderator role."""
    ids = config.roles.moderator_role_ids
    roles = getattr(member, "roles", ())
    if ids:
        return any(getattr(r, "id", None) in ids for r in roles)
    return any(r.name == config.roles.moderator for r in roles)


def moderator_roles(guild: Any, config: Any) -> list[Any]:
    """Every moderator role of the guild: those of the configured IDs that
    exist, the main one (`moderator_id`) first; without IDs the role named
    `[roles] moderator`. Empty when none is found."""
    ids = config.roles.moderator_role_ids
    if ids:
        return [r for rid in ids if (r := guild.get_role(rid)) is not None]
    named = next((r for r in guild.roles if r.name == config.roles.moderator), None)
    return [] if named is None else [named]


def moderator_role(guild: Any, config: Any) -> Any:
    """The guild's main moderator role (`moderator_id`, the first configured ID,
    or by name without IDs), or None."""
    ids = config.roles.moderator_role_ids
    if ids:
        return guild.get_role(ids[0])
    return next((r for r in guild.roles if r.name == config.roles.moderator), None)


def is_server_mod(member: Any, config: Any) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and (
        getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False)
    ):
        return True
    return has_moderator_role(member, config)


def is_admin(member: Any) -> bool:
    """Administrator, or the server owner."""
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and getattr(perms, "administrator", False):
        return True
    guild = getattr(member, "guild", None)
    return guild is not None and getattr(guild, "owner_id", None) == getattr(member, "id", None)


def moderator_only() -> Any:
    """App-command check: server moderators only (`is_server_mod`). Unlike
    `has_permissions`, it passes moderator-role holders whatever their
    permissions, e.g. when an admin re-scoped a command in Integrations."""

    async def predicate(interaction: discord.Interaction) -> bool:
        config = getattr(interaction.client, "config", None)
        if config is not None and is_server_mod(interaction.user, config):
            return True
        await interaction.response.send_message(NOT_MODERATOR, ephemeral=True)
        return False

    return app_commands.check(predicate)


def admin_only() -> Any:
    """App-command check: administrators and the server owner only (`is_admin`).
    Visibility (`default_permissions(ADMIN)`) is only a convenience: this is the check."""

    async def predicate(interaction: discord.Interaction) -> bool:
        if is_admin(interaction.user):
            return True
        await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
        return False

    return app_commands.check(predicate)


def outranks(actor: Any, target: Any) -> bool:
    """`actor` sits above `target` in the role order (or owns the server)."""
    guild = getattr(actor, "guild", None)
    if guild is not None and getattr(guild, "owner_id", None) == actor.id:
        return True
    return actor.top_role > target.top_role
