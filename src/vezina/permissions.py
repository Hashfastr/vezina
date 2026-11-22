"""Who counts as a server moderator: one definition for every feature.

A server moderator has Administrator or Manage Server, or holds the moderator
role. Set `[roles] moderator_id` to match that role by ID: role names aren't
unique, so anyone able to create roles could otherwise mint a "Moderator".
Without it the role is matched by `[roles] moderator` (its name).
"""

from __future__ import annotations

from typing import Any


def has_moderator_role(member: Any, config: Any) -> bool:
    role_id = getattr(config.roles, "moderator_id", 0)
    roles = getattr(member, "roles", ())
    if role_id:
        return any(getattr(r, "id", None) == role_id for r in roles)
    return any(r.name == config.roles.moderator for r in roles)


def moderator_role(guild: Any, config: Any) -> Any:
    """The guild's moderator role (by ID when configured), or None."""
    role_id = getattr(config.roles, "moderator_id", 0)
    if role_id:
        return guild.get_role(role_id)
    return next((r for r in guild.roles if r.name == config.roles.moderator), None)


def is_server_mod(member: Any, config: Any) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and (
        getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False)
    ):
        return True
    return has_moderator_role(member, config)


def outranks(actor: Any, target: Any) -> bool:
    """`actor` sits above `target` in the role order (or owns the server)."""
    guild = getattr(actor, "guild", None)
    if guild is not None and getattr(guild, "owner_id", None) == actor.id:
        return True
    return actor.top_role > target.top_role
