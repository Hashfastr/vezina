"""Declarative server layout: roles, categories, channels and who may see what.

Permissions are expressed with a small abstract `Access` value; `overwrites()`
turns it into {role_name: (allow_flags, deny_flags)} using discord.Permissions
flag names. Nothing here talks to Discord, so the whole layout is unit-testable.

Rules baked into `overwrites()`:
- Moderator can always view (and post, even in read-only channels). Overwrites
  name it by `[roles] moderator`, which stands for every moderator role:
  `layout.materialize.guild_roles` maps that name to all the roles
  `permissions.moderator_roles` resolves (by `moderator_id`/`moderator_ids`
  when set), and each gets the same overwrite. Likewise the moderator RoleSpec
  is the role /setup creates when none is configured, and its permissions are
  added to every moderator role.
- Unverified is denied view unless the Access says `unverified=True`.
- Exiled is denied view unless the Access says `exiled=True` (only #exile).
  Exiled members hold no other role (cogs.exile), so no role allow undoes it.
- `view=None` means public; a tuple restricts view to those roles (+Moderator).
- Use External Apps is denied to @everyone in read-only channels and to
  Unverified/Exiled wherever they may view: Discord then makes a user-installed
  app's replies there ephemeral (seen only by its user) instead of public, so
  they can't post through one (defence in depth for cogs.moderation, which
  moderates such replies as the invoker's own messages).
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
# opens the OG voice channels (names.OG_VOICE_CHANNELS); given by hand
OG_BLACKJACK = "OG Blackjack"

ChannelKind = Literal["text", "voice"]
Flags = frozenset[str]
Overwrites = dict[str, tuple[Flags, Flags]]

SEND_FLAGS = (
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
)
# Denied, user-installed apps (not installed to the server) still run but only
# answer ephemerally.
EXTERNAL_APPS_FLAG = "use_external_apps"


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
    # names the channel had before: /setup renames one in its category in place
    # (layout.reconcile.RenameChannel) rather than creating the channel anew
    former_names: tuple[str, ...] = ()
    # the category it was in under a former name, when it moved too: /setup
    # renames the one there (and moves it) as well
    former_category: str = ""


@dataclass(frozen=True)
class CategorySpec:
    name: str
    channels: tuple[ChannelSpec, ...] = ()
    access: Access = field(default_factory=Access)
    # names the category had before: /setup renames one still under one of them
    # in place (layout.reconcile.RenameCategory), channels and all
    former_names: tuple[str, ...] = ()

    def channel_access(self, channel: ChannelSpec) -> Access:
        return channel.access if channel.access is not None else self.access


@dataclass(frozen=True)
class ServerSpec:
    roles: tuple[RoleSpec, ...]
    categories: tuple[CategorySpec, ...]
    role_names: RolesConfig  # needed to resolve Moderator/Unverified in overwrites()
    # what the layout dropped: /setup archives these text channels (by the category
    # they are in) and deletes these categories once empty (layout.reconcile)
    retired_channels: dict[str, tuple[str, ...]] = field(default_factory=dict)
    retired_categories: tuple[str, ...] = ()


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
        p.deny(EVERYONE, [*SEND_FLAGS, EXTERNAL_APPS_FLAG])
        if not access.allow_reactions:
            p.deny(EVERYONE, ["add_reactions"])
        p.allow(roles.moderator, ["send_messages", "add_reactions"])
    for role in access.deny:
        p.deny(role, ["view_channel"])
    if access.unverified:
        p.allow(roles.unverified, ["view_channel"])
        p.deny(roles.unverified, [EXTERNAL_APPS_FLAG])
    else:
        p.deny(roles.unverified, ["view_channel"])
    if access.exiled:
        p.allow(roles.exiled, ["view_channel"])
        p.deny(roles.exiled, [EXTERNAL_APPS_FLAG])
    else:
        p.deny(roles.exiled, ["view_channel"])
    p.allow(roles.moderator, ["view_channel"])
    return p.freeze()


def settable_overwrites(
    mapping: Overwrites, bot_flags: frozenset[str] | None
) -> tuple[Overwrites, frozenset[str]]:
    """(`mapping` without the flags the bot doesn't hold, those flags). Discord
    lets a bot allow or deny in an overwrite only permissions it holds, and
    refuses the whole edit otherwise. `bot_flags=None` means Administrator."""
    if bot_flags is None:
        return mapping, frozenset()
    used = frozenset(f for allow, deny in mapping.values() for f in allow | deny)
    missing = used - bot_flags
    if not missing:
        return mapping, missing
    kept = {r: (allow - missing, deny - missing) for r, (allow, deny) in mapping.items()}
    return {r: (a, d) for r, (a, d) in kept.items() if a or d}, missing


def _text(*named_topics: tuple[str, str]) -> tuple[ChannelSpec, ...]:
    """Text channels from (name, topic) pairs, with their category's access."""
    return tuple(ChannelSpec(n, topic=topic) for n, topic in named_topics)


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
        RoleSpec(r.news),
        RoleSpec(r.swear_jar),
        RoleSpec(r.gambling),  # opens the stocks category (💰 in #role-select)
        RoleSpec(r.team_moderator, color=0x95A5A6),  # cosmetic badge for team mods
        RoleSpec(r.exiled),  # hidden: not hoisted, not mentionable
        RoleSpec(OG_BLACKJACK),  # opens the OG voice channels
    )
    # team roles are mentionable: a post in #news mentioning one is forwarded
    # to the team's feed (cogs.feeds), and Discord only offers a role nobody may
    # mention to members who may mention @everyone
    return base + tuple(RoleSpec(t.name, color=t.color, mentionable=True) for t in TEAMS)


def _team_category(team: Team) -> CategorySpec:
    access = Access(view=(team.name,))
    return CategorySpec(
        names.team_category(team),
        (
            ChannelSpec(
                names.team_channel(team, "general"),
                topic=f"{team.name} fan chat: games, trades and everything {team.common_name}.",
            ),
            ChannelSpec(names.team_channel(team, "memes"), topic=f"{team.name} memes and jokes."),
            ChannelSpec(
                names.team_channel(team, "feed"),
                topic=f"{team.name} news, posted by the bot.",
                access=Access(view=(team.name,), read_only=True),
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
                ChannelSpec(
                    names.WELCOME,
                    topic="Start here: press Get started to unlock the server.",
                    access=Access(read_only=True, unverified=True),
                ),
                ChannelSpec(  # members may react to announcements
                    names.ANNOUNCEMENTS,
                    topic="Server news from the staff.",
                    access=Access(read_only=True, unverified=True, allow_reactions=True),
                ),
                ChannelSpec(
                    names.RULES, topic="The server rules: read them before posting.", access=info
                ),
                ChannelSpec(
                    names.TEAM_SELECT,
                    topic="React with your team's logo to join its fan category.",
                    access=Access(read_only=True, allow_reactions=True),
                ),
                ChannelSpec(
                    names.ROLE_SELECT,
                    topic="React to pick opt-in roles, like 🤬 for the Swear Jar or 💰 "
                    "for Gambling; "
                    "remove your reaction to drop one. "
                    "If 🤬 doesn't match what you see, tap it twice.",
                    access=Access(read_only=True, allow_reactions=True),
                ),
                ChannelSpec(  # opt-in (/newsfeed); moderators post, the bot forwards
                    names.NEWS,
                    topic="NHL news headlines, posted by the bot.",
                    access=Access(view=(r.news,), read_only=True),
                    former_names=names.FORMER_NAMES[names.NEWS],
                    former_category=names.NEWS_CATEGORY,
                ),
            ),
            Access(unverified=True),  # category shown; channels decide individually
        ),
        CategorySpec(
            names.GAMES,
            (
                ChannelSpec(
                    names.STANDINGS,
                    topic="NHL standings by division, kept up to date by the bot.",
                    access=read_only,
                ),
            ),
        ),
        CategorySpec(
            names.HOCKEY,
            (
                *_text(
                    (
                        names.GENERAL,
                        "League-wide hockey talk: games, trades and news from the NHL.",
                    ),
                    (names.SERIOUS, "Serious hockey discussion: analysis and debate, no memes."),
                    (names.MEMES, "Hockey memes and jokes."),
                ),
                ChannelSpec(
                    names.FREAKY_MEMES,
                    topic="Edgier hockey memes for adults, still within the rules.",
                    access=Access(deny=(r.minor,)),
                ),
                ChannelSpec(
                    names.SKRUM,
                    topic="Heated arguments land here, moved by the moderators: cool off.",
                ),
            ),
        ),
        CategorySpec(
            names.COMMUNITY,
            (
                # the bot posts; members may still react
                ChannelSpec(
                    names.BOARDING,
                    topic="The starboard: posts the server reacted to most, reposted by the bot.",
                    access=Access(read_only=True, allow_reactions=True),
                ),
                *_text(
                    (names.FOOD, "Food and drink talk."),
                    (names.GAMING, "Video games and gaming talk."),
                    (names.HOBBIES, "Hobbies and interests beyond hockey."),
                ),
                ChannelSpec(  # opt-in: 🤬 in #role-select (cogs.role_select)
                    names.SWEAR_JAR,
                    topic="Who swore, where and when; never the word. "
                    "Remove your 🤬 in #role-select to hide it.",
                    access=Access(view=(r.swear_jar,), read_only=True),
                ),
            ),
        ),
        CategorySpec(
            names.OTHER_SPORTS_CATEGORY,
            _text(
                (names.FOOTBALL, "American and Canadian football: NFL, CFL and college."),
                (names.SOCCER, "Soccer: the Premier League, MLS, the World Cup and more."),
                (names.F1, "Formula 1: races, drivers and teams."),
                (names.PLANES, "Planes and aviation: airliners, airshows and spotting."),
                (names.OTHER_SPORTS, "Every other sport that isn't hockey."),
            ),
        ),
        CategorySpec(  # opt-in: 💰 in #role-select (cogs.role_select)
            names.STOCKS,
            (
                ChannelSpec(
                    names.THE_BOOKS,
                    former_names=names.FORMER_NAMES[names.THE_BOOKS],
                    # betting's commands exist only with [parlays] enabled (cogs.parlays)
                    topic=(
                        "Trade fake points on team stocks, bet them on games (/bet, "
                        "/balance) and talk markets."
                        if config.parlays.enabled
                        else "Trade fake points on team stocks and talk markets."
                    ),
                ),
                ChannelSpec(
                    names.TICKERS,
                    topic="Every team's stock chart, redrawn with the standings.",
                    access=Access(view=(r.gambling,), read_only=True),
                ),
            ),
            Access(view=(r.gambling,)),
            former_names=names.FORMER_NAMES[names.STOCKS],
        ),
        CategorySpec(
            names.VOICE,
            tuple(
                ChannelSpec(
                    n,
                    kind="voice",
                    access=Access(view=(OG_BLACKJACK,)) if n in names.OG_VOICE_CHANNELS else None,
                )
                for n in names.VOICE_CHANNELS
            ),
        ),
        CategorySpec(
            names.STAFF,
            _text(
                (names.MODERATORS, "Staff discussion."),
                (names.MOD_REPORTS, "Auto-moderation reports and security alerts."),
                (names.MOD_LOG, "One line per join, leave, deletion and moderator action."),
                (names.FEEDBACK, "Anonymous notes members send with /feedback."),
                (names.MOD_APPROVALS, "Team GIF changes awaiting a decision."),
                (names.GAME_SIM, "Replays of finished games from /gamesim (debug mode)."),
            ),
            mods_only,
        ),
        CategorySpec(names.ARCHIVE, (), mods_only),
        CategorySpec(
            names.EXILE_CATEGORY,
            (ChannelSpec(names.EXILE, topic="Where exiled members may talk to the moderators."),),
            Access(view=(), exiled=True),
        ),
        *(_team_category(t) for t in TEAMS),
    )
    return ServerSpec(_roles(r), categories, r, names.RETIRED_CHANNELS, names.RETIRED_CATEGORIES)
