"""Diff the desired layout (ServerSpec) against a guild snapshot into actions.

Pure: no Discord calls. The result is a list of small frozen action dataclasses,
ordered roles -> categories -> channels, which the setup cog applies.

Guarantees:
- Never deletes or renames anything; unknown roles/channels are left alone.
- Channels are matched by name only (kind is not compared).
- Every category/channel that already exists gets a SyncOverwrites (a moved
  channel's MoveChannel carries its overwrites instead: one edit does both),
  so a snapshot that already matches the spec yields only SyncOverwrites actions.
  The apply layer skips those whose overwrites are already correct, so
  re-running is idempotent in effect.
"""

from __future__ import annotations

from dataclasses import dataclass, field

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


@dataclass(frozen=True)
class CreateRole:
    name: str
    color: int = 0
    hoist: bool = False
    mentionable: bool = False


@dataclass(frozen=True)
class CreateCategory:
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
class SyncOverwrites:
    """Set the overwrites of an existing category (is_category) or channel."""

    name: str
    is_category: bool
    overwrites: Overwrites


Action = CreateRole | CreateCategory | CreateChannel | MoveChannel | SyncOverwrites


def reconcile(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    return [
        *_role_actions(spec, snapshot),
        *_category_actions(spec, snapshot),
        *_channel_actions(spec, snapshot),
    ]


def _role_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    return [
        CreateRole(r.name, r.color, r.hoist, r.mentionable)
        for r in spec.roles
        if r.name not in snapshot.roles
    ]


def _category_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    actions: list[Action] = []
    for cat in spec.categories:
        ow = overwrites(cat.access, spec.role_names)
        if cat.name in snapshot.categories:
            actions.append(SyncOverwrites(cat.name, True, ow))
        else:
            actions.append(CreateCategory(cat.name, ow))
    return actions


def _channel_actions(spec: ServerSpec, snapshot: GuildSnapshot) -> list[Action]:
    actions: list[Action] = []
    for cat in spec.categories:
        for ch in cat.channels:
            ow = overwrites(cat.channel_access(ch), spec.role_names)
            if ch.name not in snapshot.locations:
                actions.append(CreateChannel(ch.name, ch.kind, cat.name, ch.topic, ow))
                continue
            if snapshot.locations[ch.name] != cat.name:
                actions.append(MoveChannel(ch.name, cat.name, ow))
            else:
                actions.append(SyncOverwrites(ch.name, False, ow))
    return actions
