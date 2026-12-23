"""Only server moderators and admins may add Discord scheduled events.

Discord's Create Events / Manage Events permissions come from roles (@everyone
included) and from channel/category overwrites. /setup (cogs.event_perms)
takes them from every role that isn't staff and neutralizes overwrites that
allow them to anyone else; the moderator role gets them from the layout
(permissions.MODERATOR_ROLE_PERMS).

Left alone: staff roles (Administrator or Manage Server, the moderator role,
the configured admin role) and bot roles (the bot's own included: it needs both
to post game events). Integration roles held by people, such as Server Booster
or Twitch subscribers, are stripped like any other. In overwrites, server
moderators and bots are left alone too. An admin is asked to fix roles the bot
can't: those above its top role, and those the bot holds itself (stripping one
could take its own event permissions).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

EVENT_FLAGS = ("create_events", "manage_events")
LABELS = {"create_events": "Create Events", "manage_events": "Manage Events"}

ABOVE_BOT = "it sits above the bot's role"
HELD_BY_BOT = "the bot has this role: give both to the bot's own role first"


def labels(flags: Iterable[str]) -> str:
    """('manage_events', 'create_events') -> 'Create Events, Manage Events'."""
    return ", ".join(LABELS[f] for f in EVENT_FLAGS if f in set(flags))


def role_label(name: str) -> str:
    return name if name.startswith("@") else f"@{name}"


@dataclass(frozen=True)
class RoleInfo:
    id: int
    name: str
    flags: frozenset[str]  # the event flags the role grants
    staff: bool  # Administrator, Manage Server, the moderator or admin role
    bot: bool  # a bot's own role (not an integration role people hold)
    editable: bool  # below the bot's top role (or @everyone)
    held_by_bot: bool  # the bot has it (@everyone aside)


@dataclass(frozen=True)
class RoleStrip:
    id: int
    name: str
    flags: frozenset[str]  # to take away
    blocker: str | None  # why an admin must do it by hand; None: the bot will


def plan_roles(roles: Iterable[RoleInfo]) -> list[RoleStrip]:
    """The non-staff, non-bot roles that grant an event permission."""
    return [
        RoleStrip(r.id, r.name, r.flags, blocker(r))
        for r in roles
        if r.flags and not r.staff and not r.bot
    ]


def blocker(role: RoleInfo) -> str | None:
    if not role.editable:
        return ABOVE_BOT
    if role.held_by_bot:
        return HELD_BY_BOT
    return None


@dataclass(frozen=True)
class OverwriteInfo:
    target_id: int
    allowed: frozenset[str]  # the event flags the overwrite allows
    exempt: bool  # staff role or member, bot role, a bot


def overwrites_to_clear(overwrites: Iterable[OverwriteInfo]) -> list[int]:
    """Targets whose overwrite allows an event permission it shouldn't."""
    return [o.target_id for o in overwrites if o.allowed and not o.exempt]


def manual_note(strip: RoleStrip, why: str) -> str:
    return (
        f"⚠️ Remove {labels(strip.flags)} from {role_label(strip.name)} yourself "
        f"(Server Settings → Roles; {why}): only moderators may add events."
    )


def summary(roles: int, overwrites: int) -> str | None:
    """The /setup line, or None when nothing changed."""
    parts = []
    if roles:
        parts.append(f"{roles} role{'s' if roles != 1 else ''}")
    if overwrites:
        parts.append(f"{overwrites} channel overwrite{'s' if overwrites != 1 else ''}")
    if not parts:
        return None
    return f"Create/Manage Events taken from {' and '.join(parts)} (moderators only)"
