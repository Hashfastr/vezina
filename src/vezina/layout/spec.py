"""Declarative server layout: roles, categories, channels and who may see what.

Permissions are expressed with a small abstract `Access` value; `overwrites()`
turns it into {role_name: (allow_flags, deny_flags)} using discord.Permissions
flag names. Nothing here talks to Discord, so the whole layout is unit-testable.

Rules baked into `overwrites()`:
- Moderator can always view (and post, even in read-only channels). Overwrites
  name it by `[roles] moderator`; `layout.materialize.guild_roles` maps that
  name to the role `permissions.moderator_role` resolves (by ID when set).
- Unverified is denied view unless the Access says `unverified=True`.
- Exiled is denied view unless the Access says `exiled=True` (only #exile).
  Exiled members hold no other role (cogs.exile), so no role allow undoes it.
- `view=None` means public; a tuple restricts view to those roles (+Moderator).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from vezina import names
from vezina.config import Config, RolesConfig
from vezina.nhl.teams import TEAMS, Team
from vezina.permissions import MODERATOR_ROLE_PERMS

EVERYONE = "@everyone"

ChannelKind = Literal["text", "voice"]
Flags = frozenset[str]
Overwrites = dict[str, tuple[Flags, Flags]]

SEND_FLAGS = (
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
)


@dataclass(frozen=True)
class Access:
    """Who may see a channel/category and whether they may post.

    view:            None = everyone; otherwise only these role names (+Moderator).
    deny:            role names explicitly denied view (e.g. the minor role).
    read_only:       members may not post (Moderator still can).
    allow_reactions: with read_only, still allow adding reactions.
    unverified:      the Unverified role may view.
    exiled:          the Exiled role may view (and post: only the Exile category).
    """

    view: tuple[str, ...] | None = None
    deny: tuple[str, ...] = ()
    read_only: bool = False
    allow_reactions: bool = False
    unverified: bool = False
    exiled: bool = False


@dataclass(frozen=True)
class RoleSpec:
    name: str
    color: int = 0
    hoist: bool = False
    mentionable: bool = False
    permissions: tuple[str, ...] = ()  # server-wide permissions /setup adds (never removes)


@dataclass(frozen=True)
class ChannelSpec:
    name: str
    kind: ChannelKind = "text"
    topic: str = ""
    access: Access | None = None  # None = same as the category


@dataclass(frozen=True)
class CategorySpec:
    name: str
    channels: tuple[ChannelSpec, ...] = ()
    access: Access = field(default_factory=Access)

    def channel_access(self, channel: ChannelSpec) -> Access:
        return channel.access if channel.access is not None else self.access


@dataclass(frozen=True)
class ServerSpec:
    roles: tuple[RoleSpec, ...]
    categories: tuple[CategorySpec, ...]
    role_names: RolesConfig  # needed to resolve Moderator/Unverified in overwrites()

    def category(self, name: str) -> CategorySpec:
        return next(c for c in self.categories if c.name == name)


class _Perms:
    """Accumulates allow/deny flags per role name."""

    def __init__(self) -> None:
        self.result: dict[str, tuple[set[str], set[str]]] = {}

    def _entry(self, role: str) -> tuple[set[str], set[str]]:
        return self.result.setdefault(role, (set(), set()))

    def allow(self, role: str, flags: Iterable[str]) -> None:
        self._entry(role)[0].update(flags)

    def deny(self, role: str, flags: Iterable[str]) -> None:
        self._entry(role)[1].update(flags)

    def freeze(self) -> Overwrites:
        return {r: (frozenset(a), frozenset(d)) for r, (a, d) in self.result.items()}


def overwrites(access: Access, roles: RolesConfig) -> Overwrites:
    """Translate an Access into {role_name: (allow_flags, deny_flags)}."""
    p = _Perms()
    if access.view is not None:
        p.deny(EVERYONE, ["view_channel"])
        for role in access.view:
            p.allow(role, ["view_channel"])
    if access.read_only:
        p.deny(EVERYONE, SEND_FLAGS)
        if not access.allow_reactions:
            p.deny(EVERYONE, ["add_reactions"])
        p.allow(roles.moderator, ["send_messages", "add_reactions"])
    for role in access.deny:
        p.deny(role, ["view_channel"])
    if access.unverified:
        p.allow(roles.unverified, ["view_channel"])
    else:
        p.deny(roles.unverified, ["view_channel"])
    if access.exiled:
        p.allow(roles.exiled, ["view_channel"])
    else:
        p.deny(roles.exiled, ["view_channel"])
    p.allow(roles.moderator, ["view_channel"])
    return p.freeze()


def home_category(spec: ServerSpec, channel_name: str) -> str | None:
    """Name of the category a spec channel belongs in, or None if not in the spec."""
    for category in spec.categories:
        if any(ch.name == channel_name for ch in category.channels):
            return category.name
    return None


def channel_overwrites(spec: ServerSpec, channel_name: str) -> Overwrites | None:
    """The overwrites a spec channel should carry, or None if not in the spec."""
    for category in spec.categories:
        for channel in category.channels:
            if channel.name == channel_name:
                return overwrites(category.channel_access(channel), spec.role_names)
    return None


def _text(*channel_names: str, access: Access | None = None) -> tuple[ChannelSpec, ...]:
    return tuple(ChannelSpec(n, access=access) for n in channel_names)


def _roles(r: RolesConfig) -> tuple[RoleSpec, ...]:
    base = (
        RoleSpec(
            r.moderator,
            color=0x2ECC71,
            hoist=True,
            mentionable=True,
            permissions=MODERATOR_ROLE_PERMS,
        ),
        RoleSpec(r.unverified),
        RoleSpec(r.minor),  # hidden: not hoisted, not mentionable
        RoleSpec(r.male),
        RoleSpec(r.female),
        RoleSpec(r.unspecified),
        RoleSpec(r.women_in_hockey),
        RoleSpec(r.news),
        RoleSpec(r.team_moderator, color=0x95A5A6),  # cosmetic badge for team mods
        RoleSpec(r.exiled),  # hidden: not hoisted, not mentionable
    )
    return base + tuple(RoleSpec(t.name, color=t.color) for t in TEAMS)


def _team_category(team: Team) -> CategorySpec:
    access = Access(view=(team.name,))
    return CategorySpec(
        names.team_category(team),
        (
            ChannelSpec(names.team_channel(team, "general")),
            ChannelSpec(names.team_channel(team, "memes")),
            ChannelSpec(
                names.team_channel(team, "feed"), access=Access(view=(team.name,), read_only=True)
            ),
        ),
        access,
    )


def build_spec(config: Config) -> ServerSpec:
    """The full desired server layout for this config."""
    r = config.roles
    read_only = Access(read_only=True)
    # members still in onboarding may read what's new and the rules
    info = Access(read_only=True, unverified=True)
    mods_only = Access(view=())
    categories = (
        CategorySpec(
            names.INFORMATION,
            (
                ChannelSpec(names.WELCOME, access=Access(read_only=True, unverified=True)),
                ChannelSpec(  # members may react to announcements
                    names.ANNOUNCEMENTS,
                    access=Access(read_only=True, unverified=True, allow_reactions=True),
                ),
                ChannelSpec(names.RULES, access=info),
                ChannelSpec(names.HELP, access=Access()),
            ),
            Access(unverified=True),  # category shown; channels decide individually
        ),
        CategorySpec(
            names.ROLES,
            (ChannelSpec(names.TEAM_SELECT, access=Access(read_only=True, allow_reactions=True)),),
        ),
        CategorySpec(names.GAMES, (ChannelSpec(names.STANDINGS, access=read_only),)),
        CategorySpec(
            names.HOCKEY,
            (
                *_text(names.GENERAL, names.SERIOUS, names.MEMES),
                ChannelSpec(names.FREAKY_MEMES, access=Access(deny=(r.minor,))),
                ChannelSpec(names.SKRUM),
            ),
        ),
        CategorySpec(
            names.COMMUNITY,
            (
                # the bot posts; members may still react
                ChannelSpec(names.BOARDING, access=Access(read_only=True, allow_reactions=True)),
                *_text(names.FOOD, names.OTHER_SPORTS, names.GAMING, names.HOBBIES),
            ),
        ),
        CategorySpec(
            names.SPECIAL_ZONES,
            (ChannelSpec(names.WOMEN_IN_HOCKEY, access=Access(view=(r.women_in_hockey,))),),
        ),
        CategorySpec(
            names.STOCKS,
            (ChannelSpec(names.STOCKS_CHAT), ChannelSpec(names.TICKERS, access=read_only)),
        ),
        CategorySpec(
            names.VOICE,
            # each voice channel with a text channel beside it
            tuple(
                spec
                for n in names.VOICE_CHANNELS
                for spec in (ChannelSpec(n, kind="voice"), ChannelSpec(names.voice_text(n)))
            ),
        ),
        CategorySpec(
            names.NEWS,
            (ChannelSpec(names.NEWS_FEED),),
            Access(view=(r.news,), read_only=True),
        ),
        CategorySpec(
            names.STAFF,
            _text(
                names.MODERATORS,
                names.MOD_REPORTS,
                names.MOD_LOG,
                names.FEEDBACK,
                names.MOD_APPROVALS,
                names.GAME_SIM,
            ),
            mods_only,
        ),
        CategorySpec(names.ARCHIVE, (), mods_only),
        CategorySpec(
            names.EXILE_CATEGORY, (ChannelSpec(names.EXILE),), Access(view=(), exiled=True)
        ),
        *(_team_category(t) for t in TEAMS),
    )
    return ServerSpec(_roles(r), categories, r)
