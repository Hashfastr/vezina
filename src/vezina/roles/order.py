"""/role-order: pure planning for the server's role order.

Wanted order, top to bottom:

1. whatever sits above the admin role (`[roles] admin`, "Bettmens"): untouched
2. the admin role
3. the moderator roles (`permissions.moderator_roles`), in their current
   relative order
4. the bot's own role (Vezina)
5. Server Booster
6. the 32 team roles, alphabetical by name
7. every other coloured role, in their current relative order
8. uncoloured roles, in their current relative order (then @everyone)

A bot may only move roles strictly below its own top role, so the plan only
reorders those ("movable"); roles that belong elsewhere but sit at or above the
bot (the admin and moderator roles below it, a team role above it) become
notes for an admin (one per moderator role).

Permission flow. Channel overwrites resolve the same whatever the role order,
but the role hierarchy decides who may act on whom. HIERARCHY_PERMS are the
role permissions Discord limits to targets below the holder's top role:

- administrator: implies all the others;
- manage_roles: edit, assign and remove only roles below one's top role;
- kick_members, ban_members, moderate_members (timeout): only members whose
  top role is lower;
- manage_nicknames: only members whose top role is lower;
- manage_guild: not hierarchy-gated by Discord itself, but staff-detecting
  moderation bots commonly treat it as staff and compare top roles, so it is
  kept conservatively (such roles are rare beyond the moderator roles).

Discord (and `permissions.outranks`) compares the members' top roles, and a
member's top role may grant nothing itself (Helper with Kick Members under a
team role), so the caller passes those top roles as `extra_pinned`.

The rule (strict): every role holding one of them, and every `extra_pinned`
role, outranks exactly the same roles after the reorder as before. That is
equivalent to pinning those roles at their current rank and reordering the
others only between consecutive pinned roles, which is what the planner does;
`hierarchy_changes` checks a plan independently. When @everyone holds one of
them, any role may be a moderating member's top role: nothing moves. Team
roles are stripped of their role-level permissions first (they must hold
none: their access comes from category and channel overwrites), so a stray
Kick Members on a team role doesn't pin it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

HIERARCHY_PERMS = frozenset(
    {
        "administrator",
        "manage_roles",
        "kick_members",
        "ban_members",
        "moderate_members",
        "manage_nicknames",
        "manage_guild",
    }
)

# buckets, top to bottom
ADMIN, MODERATOR, BOT, BOOSTER, TEAM, COLOURED, PLAIN = range(7)
LABELS = {
    "administrator": "Administrator",
    "manage_guild": "Manage Server",
    "moderate_members": "Timeout Members",
    "mention_everyone": "Mention @everyone",
    "view_guild_insights": "View Server Insights",
}


def label(flag: str) -> str:
    return LABELS.get(flag, flag.replace("_", " ").title())


def labels(flags: Iterable[str]) -> str:
    return ", ".join(sorted(label(f) for f in flags))


@dataclass(frozen=True)
class RoleInfo:
    id: int
    name: str
    colour: int = 0
    position: int = 0  # Discord's: higher is higher, @everyone is 0
    managed: bool = False
    permissions: frozenset[str] = frozenset()  # granted role-level flags
    is_bot_role: bool = False  # the bot's own managed role (guild.self_role)
    is_booster: bool = False  # guild.premium_subscriber_role
    is_default: bool = False  # @everyone

    @property
    def hierarchy_perms(self) -> frozenset[str]:
        return self.permissions & HIERARCHY_PERMS


@dataclass(frozen=True)
class HierarchyChange:
    role_id: int
    gained: frozenset[int]  # role ids it would newly outrank
    lost: frozenset[int]  # role ids it would no longer outrank


@dataclass
class RoleOrderPlan:
    current: tuple[RoleInfo, ...] = ()  # top to bottom, without @everyone
    target: tuple[RoleInfo, ...] = ()  # the same roles, planned order
    movable: frozenset[int] = frozenset()  # ids of the roles below the bot's top role
    positions: dict[int, int] = field(default_factory=dict)  # movable role id -> position
    strip: tuple[RoleInfo, ...] = ()  # team roles whose permissions are removed first
    pinned: tuple[RoleInfo, ...] = ()  # movable, but kept in place (HIERARCHY_PERMS)
    teams: frozenset[int] = frozenset()  # ids of the team roles
    notes: list[str] = field(default_factory=list)  # for an admin to do by hand

    @property
    def changed(self) -> bool:
        return [r.id for r in self.current] != [r.id for r in self.target]

    @property
    def empty(self) -> bool:
        return not (self.changed or self.strip)


def top_down(roles: Iterable[RoleInfo]) -> list[RoleInfo]:
    """Highest first, as Discord shows them (ties: the older role, lower id, higher)."""
    return sorted(roles, key=lambda r: (-r.position, r.id))


def hierarchy_changes(
    before: Sequence[int],
    after: Sequence[int],
    perms: Mapping[int, frozenset[str]],
    extra_pinned: Iterable[int] = (),
) -> list[HierarchyChange]:
    """Roles holding HIERARCHY_PERMS, and the `extra_pinned` roles, whose set of
    outranked roles differs between two orders (role ids, top to bottom, the
    same ids in both)."""
    if sorted(before) != sorted(after):
        raise ValueError("the two orders must hold the same roles")
    guarded = {rid for rid, flags in perms.items() if flags & HIERARCHY_PERMS}
    guarded |= set(extra_pinned)
    changes = []
    for rid in sorted(guarded):
        if rid not in before:
            continue
        below_before = set(before[before.index(rid) + 1 :])
        below_after = set(after[after.index(rid) + 1 :])
        if below_before != below_after:
            changes.append(
                HierarchyChange(
                    rid,
                    frozenset(below_after - below_before),
                    frozenset(below_before - below_after),
                )
            )
    return changes


def plan_role_order(
    roles: Iterable[RoleInfo],
    *,
    bot_top_id: int,
    admin_name: str,
    moderator_ids: frozenset[int],
    team_names: Iterable[str],
    extra_pinned: frozenset[int] = frozenset(),
) -> RoleOrderPlan:
    """The order /role-order sets. `bot_top_id`: the bot's highest role (usually
    its own); `moderator_ids`: every moderator role (empty when the server has
    none); `extra_pinned`: roles kept in place whatever their permissions (the
    top roles of the members holding HIERARCHY_PERMS)."""
    teams = frozenset(team_names)
    roles = list(roles)
    everyone_flags = frozenset().union(*(r.hierarchy_perms for r in roles if r.is_default))
    current = tuple(top_down(r for r in roles if not r.is_default))
    ids = [r.id for r in current]
    p = RoleOrderPlan(
        current=current,
        target=current,
        teams=frozenset(r.id for r in current if r.name in teams),
    )
    if bot_top_id not in ids:
        p.notes.append("⚠️ The bot's role wasn't found: nothing can be reordered.")
        return p
    bot_rank = ids.index(bot_top_id)
    bot_top = current[bot_rank]
    p.movable = frozenset(ids[bot_rank + 1 :])
    admins = [r for r in current if admin_name and r.name == admin_name]
    admin = admins[0] if admins else None  # the highest, if the name repeats

    def bucket(r: RoleInfo) -> int:
        if admin is not None and r.id == admin.id:
            return ADMIN
        if r.id in moderator_ids:
            return MODERATOR
        if r.is_bot_role:
            return BOT
        if r.is_booster:
            return BOOSTER
        if r.name in teams:
            return TEAM
        return COLOURED if r.colour else PLAIN

    # team roles hold no role-level permissions: strip them (the bot only may below it)
    p.strip = tuple(r for r in current if r.name in teams and r.permissions and r.id in p.movable)
    for r in current:
        if r.name in teams and r.permissions and r.id not in p.movable:
            p.notes.append(
                f"⚠️ Remove every permission from @{r.name} yourself ({labels(r.permissions)}): "
                "team roles get their access from categories and channels."
            )
    stripped = {r.id for r in p.strip}
    effective = {r.id: (frozenset() if r.id in stripped else r.permissions) for r in current}

    # roles at or above the bot: notes only
    bot_name = f"@{bot_top.name}"
    if admin_name and admin is None:
        p.notes.append(f"⚠️ No @{admin_name} role found (`[roles] admin` in config.toml).")
    elif admin is not None and admin.id in p.movable:
        p.notes.append(f"⚠️ Drag @{admin.name} above {bot_name} yourself (Server Settings → Roles).")
    for moderator in (r for r in current if r.id in moderator_ids):
        if moderator.id in p.movable:
            p.notes.append(
                f"⚠️ Drag @{moderator.name} above {bot_name} yourself (Server Settings → Roles)."
            )
        if (
            admin is not None
            and admin.id != moderator.id
            and ids.index(moderator.id) < ids.index(admin.id)
        ):
            p.notes.append(f"⚠️ Drag @{admin.name} above @{moderator.name} yourself.")
    # only between the admin role and the bot: above the admin, or without one
    # above the bot, the roles stay untouched
    above_bot = (
        current[ids.index(admin.id) + 1 : bot_rank]
        if admin is not None and admin.id not in p.movable
        else ()
    )
    for r in above_bot:
        if bucket(r) > BOT:
            extra = (
                f" (it has {labels(r.hierarchy_perms)}: check who it should outrank)"
                if r.hierarchy_perms
                else ""
            )
            p.notes.append(f"⚠️ Drag @{r.name} below {bot_name} yourself{extra}.")

    # roles below the bot: sort within the stretches between pinned roles
    below = list(current[bot_rank + 1 :])
    rank = {r.id: i for i, r in enumerate(current)}

    def key(r: RoleInfo) -> tuple[int, str, int]:
        b = bucket(r)
        return (b, r.name.casefold() if b == TEAM else "", rank[r.id])

    if everyone_flags:
        p.notes.append(
            f"⚠️ Not reordering: @everyone has {labels(everyone_flags)}, so every role "
            "decides who its members outrank."
        )
        return p
    pinned = [r for r in below if effective[r.id] & HIERARCHY_PERMS or r.id in extra_pinned]
    p.pinned = tuple(pinned)
    pinned_ids = {r.id for r in pinned}
    planned: list[RoleInfo] = []
    stretch: list[RoleInfo] = []
    for r in below:
        if r.id in pinned_ids:
            planned += [*sorted(stretch, key=key), r]
            stretch = []
        else:
            stretch.append(r)
    planned += sorted(stretch, key=key)
    target = (*current[: bot_rank + 1], *planned)

    changes = hierarchy_changes(ids, [r.id for r in target], effective, extra_pinned)
    if changes:  # can't happen by construction; refuse rather than move anyone's reach
        by_id = {r.id: r.name for r in current}
        names = ", ".join(f"@{by_id[c.role_id]}" for c in changes)
        p.notes.append(f"⚠️ Not reordering: it would change what {names} outrank.")
        return p
    p.target = target
    p.positions = {r.id: len(planned) - i for i, r in enumerate(planned)}

    for i, r in enumerate(planned):
        b = bucket(r)
        flags = effective[r.id] & HIERARCHY_PERMS
        if r.id in pinned_ids and (
            any(bucket(o) > b for o in planned[:i]) or any(bucket(o) < b for o in planned[i + 1 :])
        ):
            why = (
                f"it has {labels(flags)}"
                if flags
                else "it is the top role of members who moderate by rank"
            )
            p.notes.append(
                f"⚠️ @{r.name} stays where it is: {why}, "
                "and moving it would change which roles it outranks. Drag it yourself if intended."
            )
    return p


def describe_order(p: RoleOrderPlan) -> list[str]:
    """Preview lines: what changes, the planned order below the bot, the notes."""
    lines: list[str] = []
    if p.strip:
        lines.append("Team roles losing their role permissions:")
        lines += [f"• @{r.name}: {labels(r.permissions)}" for r in p.strip]
    if p.changed:
        lines.append("New order below the bot's role (top to bottom):")
        lines += _compact([r for r in p.target if r.id in p.movable], p.teams)
    else:
        lines.append("Role order: already as planned.")
    if p.pinned:
        lines.append(
            "Kept in place (they moderate by rank): " + ", ".join(f"@{r.name}" for r in p.pinned)
        )
    return [*lines, *p.notes]


def _compact(roles: list[RoleInfo], teams: frozenset[int]) -> list[str]:
    """One line per role, but a run of 3+ team roles in alphabetical order as
    one line."""
    out: list[str] = []
    i = 0
    while i < len(roles):
        j = i + 1
        while (
            roles[i].id in teams
            and j < len(roles)
            and roles[j].id in teams
            and roles[j - 1].name.casefold() <= roles[j].name.casefold()
        ):
            j += 1
        if j - i >= 3:
            out.append(f"• @{roles[i].name} … @{roles[j - 1].name} ({j - i} roles, A→Z)")
            i = j
        else:
            out.append(f"• @{roles[i].name}")
            i += 1
    return out


def with_permissions(roles: Iterable[RoleInfo], cleared: Iterable[int]) -> list[RoleInfo]:
    """`roles`, with the roles in `cleared` holding no permissions (after a strip)."""
    gone = set(cleared)
    return [replace(r, permissions=frozenset()) if r.id in gone else r for r in roles]
