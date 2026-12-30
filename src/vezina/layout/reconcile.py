"""Diff the desired layout (ServerSpec) against a guild snapshot into actions.

Pure: no Discord calls. The result is a list of small frozen action dataclasses,
ordered roles -> categories -> channels -> retired channels and categories,
which the setup cog applies.

Guarantees:
- Never deletes a role or channel; unknown roles/channels are left alone. A spec
  category missing under its name takes over one under a former name
  (CategorySpec.former_names: RenameCategory), its channels with it. The other
  rename is a spec channel's (RenameChannel): missing under its name, it takes over
  a channel under one of its former names (ChannelSpec.former_names) in its
  category, or in the one it moved from (ChannelSpec.former_category), keeping its
  id, history and pins, instead of a second channel being created.
- What the layout dropped (ServerSpec.retired_*) comes last: a retired text
  channel still in its old category is archived (ArchiveChannel, never deleted),
  then each retired category is deleted (DeleteCategory), which the apply layer
  does only once nothing is left in it.
- Spec role permissions are only ever added (SyncRolePermissions), never removed.
- Roles the spec gives a colour are recoloured to it (SyncRoleColour); a role
  without a spec colour keeps the server's.
- Roles the spec makes mentionable are made so (SyncRoleMentionable), never
  the reverse.
- Channels are matched by name only (kind is not compared).
- Every category/channel that already exists gets a SyncOverwrites (a moved
  channel's MoveChannel carries its overwrites instead: one edit does both),
  so a snapshot that already matches the spec yields only SyncOverwrites actions.
  The apply layer skips those whose overwrites are already correct, so
  re-running is idempotent in effect.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from vezina.layout.spec import ChannelKind, Overwrites, ServerSpec, overwrites


@dataclass(frozen=True)
class GuildSnapshot:
    """What exists in the guild, by name.

    categories: {category_name: {channel_name: kind}}
    locations:  {channel_name: category_name or None} for every non-category channel
    """

    roles: set[str] = field(default_factory=set)
    categories: dict[str, dict[str, ChannelKind]] = field(default_factory=dict)
    locations: dict[str, str | None] = field(default_factory=dict)
    role_perms: dict[str, frozenset[str]] = field(default_factory=dict)  # granted flags
    role_colours: dict[str, int] = field(default_factory=dict)  # roles whose colour /setup owns
    # roles not mentionable whose mention setting /setup owns (not the moderators')
    unmentionable: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class CreateRole:
    name: str
    color: int = 0
    hoist: bool = False
    mentionable: bool = False


@dataclass(frozen=True)
class SyncRoleColour:
    """Recolour an existing role to its spec colour."""

    name: str
    color: int


@dataclass(frozen=True)
class SyncRoleMentionable:
    """Make an existing role mentionable (its spec says so)."""

    name: str


@dataclass(frozen=True)
class SyncRolePermissions:
    """Add `permissions` to a role (created or existing); never removes any."""

    name: str
    permissions: frozenset[str]


@dataclass(frozen=True)
class CreateCategory:
    name: str
    overwrites: Overwrites


@dataclass(frozen=True)
class RenameCategory:
    """Rename the category still under a former name, setting its overwrites in
    the same edit; its channels stay in it."""

    former_name: str
    name: str
    overwrites: Overwrites


@dataclass(frozen=True)
class CreateChannel:
    name: str
    kind: ChannelKind
    category: str
    topic: str
    overwrites: Overwrites


@dataclass(frozen=True)
class MoveChannel:
    """Move an existing channel and set its role overwrites in the same edit."""

    name: str
    category: str
    overwrites: Overwrites


@dataclass(frozen=True)
class RenameChannel:
    """Rename the channel still under a former name in `former_category` (never
    a namesake elsewhere), moving it to `category` when that differs, and set its
    role overwrites in the same edit."""

    former_name: str
    name: str
    category: str
    overwrites: Overwrites
    former_category: str = ""  # where it is now; "" = `category`


@dataclass(frozen=True)
class ArchiveChannel:
    """Archive the retired text channel `name` in `category` (services.archive)."""

    name: str
    category: str


@dataclass(frozen=True)
class DeleteCategory:
    """Delete the retired category `name`, only if nothing is left in it."""

    name: str


@dataclass(frozen=True)
class SyncOverwrites:
    """Set the overwrites of an existing category (is_category) or channel."""

    name: str
    is_category: bool
    overwrites: Overwrites


Action = (
    CreateRole
    | SyncRoleColour
    | SyncRoleMentionable
    | SyncRolePermissions
    | CreateCategory
    | RenameCategory
    | CreateChannel
    | MoveChannel
    | RenameChannel
    | SyncOverwrites
    | ArchiveChannel
    | DeleteCategory
)


def reconcile(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    categories = _category_actions(spec, snapshot)
    # the channels are matched as they will be once the categories are renamed
    renamed = {a.former_name: a.name for a in categories if isinstance(a, RenameCategory)}
    after = _with_renamed_categories(snapshot, renamed)
    return [
        *_role_actions(spec, snapshot),
        *categories,
        *_channel_actions(spec, after),
        *_retired_actions(spec, after),
    ]


def _with_renamed_categories(snapshot: GuildSnapshot, renamed: dict[str, str]) -> GuildSnapshot:
    if not renamed:
        return snapshot
    return replace(
        snapshot,
        categories={renamed.get(n, n): chans for n, chans in snapshot.categories.items()},
        locations={
            ch: renamed.get(cat, cat) if cat is not None else None
            for ch, cat in snapshot.locations.items()
        },
    )


def _role_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    created: list[Action] = [
        CreateRole(r.name, r.color, r.hoist, r.mentionable)
        for r in spec.roles
        if r.name not in snapshot.roles
    ]
    granted: list[Action] = []
    for r in spec.roles:
        held = snapshot.role_perms.get(r.name, frozenset())
        known = r.name not in snapshot.roles or r.name in snapshot.role_perms
        if r.permissions and known and not set(r.permissions) <= held:
            granted.append(SyncRolePermissions(r.name, frozenset(r.permissions)))
    # a colourless spec role (colour 0) leaves whatever colour the server gave it
    recoloured: list[Action] = [
        SyncRoleColour(r.name, r.color)
        for r in spec.roles
        if r.color and r.name in snapshot.role_colours and snapshot.role_colours[r.name] != r.color
    ]
    mentionable: list[Action] = [
        SyncRoleMentionable(r.name)
        for r in spec.roles
        if r.mentionable and r.name in snapshot.unmentionable
    ]
    return [*created, *recoloured, *mentionable, *granted]


def _category_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    actions: list[Action] = []
    for cat in spec.categories:
        ow = overwrites(cat.access, spec.role_names)
        former = next((n for n in cat.former_names if n in snapshot.categories), None)
        if cat.name in snapshot.categories:
            actions.append(SyncOverwrites(cat.name, True, ow))
        elif former is not None:
            actions.append(RenameCategory(former, cat.name, ow))
        else:
            actions.append(CreateCategory(cat.name, ow))
    return actions


def _channel_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    actions: list[Action] = []
    for cat in spec.categories:
        for ch in cat.channels:
            ow = overwrites(cat.channel_access(ch), spec.role_names)
            if ch.name not in snapshot.locations:
                places = (cat.name, ch.former_category) if ch.former_category else (cat.name,)
                former = next(
                    (
                        (n, place)
                        for place in places
                        for n in ch.former_names
                        if n in snapshot.categories.get(place, {})
                    ),
                    None,
                )
                if former is not None:
                    name, place = former
                    moved_from = "" if place == cat.name else place
                    actions.append(RenameChannel(name, ch.name, cat.name, ow, moved_from))
                else:
                    actions.append(CreateChannel(ch.name, ch.kind, cat.name, ch.topic, ow))
                continue
            if snapshot.locations[ch.name] != cat.name:
                actions.append(MoveChannel(ch.name, cat.name, ow))
            else:
                actions.append(SyncOverwrites(ch.name, False, ow))
    return actions


def _retired_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    """Archive the retired text channels still in their old category, then
    delete the retired categories the server still has."""
    archived: list[Action] = [
        ArchiveChannel(name, category)
        for category, retired in spec.retired_channels.items()
        for name in retired
        if snapshot.categories.get(category, {}).get(name) == "text"
    ]
    deleted: list[Action] = [
        DeleteCategory(name) for name in spec.retired_categories if name in snapshot.categories
    ]
    return [*archived, *deleted]
