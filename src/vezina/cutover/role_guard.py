"""Which of the server's roles may become a team role (/cutover map-role, and
/setup's adoption in cogs.setup.adopt_team_roles).

Anyone can self-assign a team role in #team-select (cogs.roles finds team roles
by name), so turning a privileged role into one would hand its powers, and its
place in the role hierarchy, to every member. Refused: @everyone, managed roles
(bots, integrations, the booster role), Vezina's own non-team roles (staff,
onboarding, Exiled...), every moderator role (`permissions.moderator_roles`)
and the admin role, roles holding any DANGEROUS_PERMS flag, roles whose
channel or category overwrites allow one
(Manage Messages in one channel is still moderation; Manage Permissions there
lets them edit its overwrites), roles at or above the bot's top role and, for a
command, roles at or above the caller's top role (unless the caller owns the
server). An adopted role is stripped of every role-level permission anyway
(team roles get access only through overwrites), but its overwrites stay; this
guard keeps staff roles out entirely. A View Channel allow alone is not
refused: an old team role's own channels are the usual case.
"""

from __future__ import annotations

from typing import Any

from vezina.layout.spec import build_spec
from vezina.nhl.teams import TEAMS
from vezina.permissions import moderator_roles
from vezina.roles.order import label

DANGEROUS_PERMS = frozenset(
    {
        "administrator",
        "manage_guild",
        "manage_roles",
        "manage_channels",
        "manage_messages",
        "manage_nicknames",
        "manage_threads",
        "manage_webhooks",
        "manage_events",
        "manage_expressions",
        "create_events",  # staff only on this server (cogs.event_perms)
        "kick_members",
        "ban_members",
        "moderate_members",
        "mention_everyone",
        "view_audit_log",
        "view_guild_insights",
        "view_creator_monetization_analytics",
        "move_members",
        "mute_members",
        "deafen_members",
        "pin_messages",
        "bypass_slowmode",
    }
)
TEAM_NAMES = frozenset(t.name for t in TEAMS)


def dangerous_flags(permissions: Any) -> list[str]:
    """The DANGEROUS_PERMS flags `permissions` grants, sorted."""
    return sorted(flag for flag, on in permissions if on and flag in DANGEROUS_PERMS)


def dangerous_overwrites(role: Any, guild: Any) -> tuple[list[str], list[str]]:
    """(flags, channel names): the DANGEROUS_PERMS flags `role`'s overwrites
    allow, and where, across every channel and category of `guild`."""
    flags: set[str] = set()
    where: list[str] = []
    for channel in getattr(guild, "channels", ()):
        overwrite = channel.overwrites.get(role)
        if overwrite is None:
            continue
        allow, _ = overwrite.pair()
        if found := dangerous_flags(allow):
            flags.update(found)
            where.append(channel.name)
    return sorted(flags), where


def protected_names(config: Any) -> frozenset[str]:
    """Vezina's own non-team roles and the configured admin role."""
    spec = {r.name for r in build_spec(config).roles}
    return frozenset((spec - TEAM_NAMES) | {config.roles.admin})


def team_role_refusal(role: Any, guild: Any, config: Any, actor: Any = None) -> str | None:
    """Why `role` may not become a team role, or None. `actor`: the member
    asking (/cutover map-role); None for /setup's adoption."""
    if role == guild.default_role:
        return "it's @everyone"
    if role.managed:
        return "it's managed by a bot or integration"
    moderator = any(role.id == r.id for r in moderator_roles(guild, config))
    if moderator or role.name in protected_names(config):
        return "it's one of the server's staff or Vezina roles"
    flags = dangerous_flags(role.permissions)
    if flags:
        return f"it holds {', '.join(label(f) for f in flags)}"
    flags, where = dangerous_overwrites(role, guild)
    if flags:
        shown = ", ".join(f"#{name}" for name in where[:5])
        more = f" and {len(where) - 5} more" if len(where) > 5 else ""
        # in an overwrite, Manage Roles is Discord's "Manage Permissions"
        names = ", ".join("Manage Permissions" if f == "manage_roles" else label(f) for f in flags)
        return f"its overwrites allow {names} in {shown}{more}"
    if not role.is_assignable():
        return "it's at or above the bot's top role"
    owner = actor is not None and getattr(guild, "owner_id", None) == actor.id
    if actor is not None and not owner and not actor.top_role > role:
        return "it's at or above your top role"
    return None
