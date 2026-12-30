from typing import Any

from tests.fakes import fake_role
from tests.layout.spec_lookup import channel_overwrites, home_category
from vezina import names
from vezina.config import Config, RolesConfig
from vezina.layout.materialize import materialize
from vezina.layout.spec import (
    EVERYONE,
    OG_BLACKJACK,
    SEND_FLAGS,
    Access,
    CategorySpec,
    RoleSpec,
    ServerSpec,
    build_spec,
    overwrites,
)
from vezina.nhl.teams import TEAMS, team

ROLES = RolesConfig()
SPEC = build_spec(Config())


def category(spec: ServerSpec, name: str) -> CategorySpec:
    return next(c for c in spec.categories if c.name == name)


def can(spec: ServerSpec, channel: str, member_roles: set[str], flag: str = "view_channel"):
    """Evaluate Discord's overwrite order: @everyone, then role denies, then role allows."""
    home = home_category(spec, channel)
    assert home is not None
    cat = category(spec, home)
    ch = next(c for c in cat.channels if c.name == channel)
    ow = overwrites(cat.channel_access(ch), spec.role_names)
    allowed = True
    e_allow, e_deny = ow.get(EVERYONE, (frozenset(), frozenset()))
    allowed = (allowed and flag not in e_deny) or flag in e_allow
    roles = [ow[r] for r in member_roles if r in ow]
    if any(flag in deny for _, deny in roles):
        allowed = False
    if any(flag in allow for allow, _ in roles):
        allowed = True
    return allowed


def all_channels(spec: ServerSpec) -> list[str]:
    return [ch.name for cat in spec.categories for ch in cat.channels]


def test_roles_present():
    role_names = {r.name for r in SPEC.roles}
    for name in (ROLES.moderator, ROLES.unverified, ROLES.minor, ROLES.news):
        assert name in role_names
    assert "Women in Hockey" not in role_names  # vezina-ll0: only its channel used it
    assert {t.name for t in TEAMS} <= role_names
    minor = next(r for r in SPEC.roles if r.name == ROLES.minor)
    assert not minor.hoist and not minor.mentionable
    assert next(r for r in SPEC.roles if r.name == "Boston Bruins").color == 0xFFB81C


def test_team_roles_are_mentionable():
    """vezina-gcm.5 (V-11): a moderator mentions a team role in #news to
    forward a post to its feed; Discord offers only mentionable roles to
    members who may not mention @everyone."""
    by_name = {r.name: r for r in SPEC.roles}
    assert all(by_name[t.name].mentionable for t in TEAMS)


def test_every_team_has_category_with_three_channels():
    for t in TEAMS:
        cat = category(SPEC, names.team_category(t))
        assert [c.name for c in cat.channels] == [
            names.team_channel(t, s) for s in names.TEAM_CHANNEL_SUFFIXES
        ]


def test_team_channels_private_and_feed_read_only():
    tor, bos = team("TOR"), team("BOS")
    general = names.team_channel(tor, "general")
    feed = names.team_channel(tor, "feed")
    assert can(SPEC, general, {tor.name})
    assert not can(SPEC, general, {bos.name})
    assert can(SPEC, general, {ROLES.moderator})
    assert can(SPEC, feed, {tor.name})
    assert not can(SPEC, feed, {tor.name}, "send_messages")
    assert can(SPEC, feed, {ROLES.moderator}, "send_messages")


def test_freaky_memes_denies_minor():
    assert can(SPEC, "freaky-memes", set())
    assert not can(SPEC, "freaky-memes", {ROLES.minor})
    assert can(SPEC, "memes", {ROLES.minor})


def test_unverified_sees_welcome_announcements_and_rules_read_only():
    visible = [ch for ch in all_channels(SPEC) if can(SPEC, ch, {ROLES.unverified})]
    assert visible == [names.WELCOME, names.ANNOUNCEMENTS, names.RULES]
    for ch in visible:
        assert not can(SPEC, ch, {ROLES.unverified}, "send_messages")


def test_exiled_only_sees_exile():
    visible = [ch for ch in all_channels(SPEC) if can(SPEC, ch, {ROLES.exiled})]
    assert visible == [names.EXILE]
    assert can(SPEC, names.EXILE, {ROLES.exiled}, "send_messages")
    assert not can(SPEC, names.EXILE, set())
    assert can(SPEC, names.EXILE, {ROLES.moderator})
    for cat in SPEC.categories:
        allow, deny = overwrites(cat.access, ROLES)[ROLES.exiled]
        assert ("view_channel" in allow) == (cat.name == names.EXILE_CATEGORY)
        assert ("view_channel" in deny) == (cat.name != names.EXILE_CATEGORY)


def test_unverified_denied_on_categories_except_information():
    for cat in SPEC.categories:
        _, deny = overwrites(cat.access, ROLES)[ROLES.unverified]
        assert ("view_channel" in deny) == (cat.name != names.INFORMATION)


def test_staff_and_archive_mods_only():
    staff = (
        names.MODERATORS,
        names.MOD_REPORTS,
        names.MOD_LOG,
        names.FEEDBACK,
        names.MOD_APPROVALS,
    )
    for ch in staff:
        assert can(SPEC, ch, {ROLES.moderator})
        assert not can(SPEC, ch, set())
        assert not can(SPEC, ch, {team("TOR").name, ROLES.news})
    archive = category(SPEC, names.ARCHIVE)
    assert archive.channels == ()
    assert EVERYONE in overwrites(archive.access, ROLES)


def test_news_is_opt_in_and_read_only_in_information():
    """vezina-ll0: #news-feed became #news, in Information, with the same access."""
    assert home_category(SPEC, names.NEWS) == names.INFORMATION
    assert can(SPEC, names.FOOD, set())
    assert not can(SPEC, names.NEWS, set())
    assert can(SPEC, names.NEWS, {ROLES.news})
    assert not can(SPEC, names.NEWS, {ROLES.news}, "send_messages")
    assert not can(SPEC, names.NEWS, {ROLES.unverified})


def test_swear_jar_is_opt_in_and_read_only():
    assert home_category(SPEC, names.SWEAR_JAR) == names.COMMUNITY
    assert ROLES.swear_jar in {r.name for r in SPEC.roles}
    assert not can(SPEC, names.SWEAR_JAR, set())
    assert not can(SPEC, names.SWEAR_JAR, {ROLES.news})
    assert can(SPEC, names.SWEAR_JAR, {ROLES.swear_jar})
    assert can(SPEC, names.SWEAR_JAR, {ROLES.moderator})
    assert not can(SPEC, names.SWEAR_JAR, {ROLES.swear_jar}, "send_messages")
    assert can(SPEC, names.FOOD, set())  # the rest of Community stays open


def test_team_select_read_only_with_reactions():
    assert not can(SPEC, names.TEAM_SELECT, set(), "send_messages")
    assert can(SPEC, names.TEAM_SELECT, set(), "add_reactions")
    assert not can(SPEC, names.RULES, set(), "add_reactions")
    assert can(SPEC, names.ANNOUNCEMENTS, set(), "add_reactions")
    assert not can(SPEC, names.ANNOUNCEMENTS, set(), "send_messages")


def test_welcome_topic_promises_no_onboarding_questions():
    """Onboarding asks nothing since 1.2: Get started lets a member in."""
    (welcome,) = (c for c in category(SPEC, names.INFORMATION).channels if c.name == names.WELCOME)
    assert welcome.topic == "Start here: press Get started to unlock the server."


def test_information_holds_the_select_channels_and_news():
    """vezina-ll0: #help is gone; #team-select, #role-select and #news moved in."""
    info = category(SPEC, names.INFORMATION)
    assert [c.name for c in info.channels] == [
        names.WELCOME,
        names.ANNOUNCEMENTS,
        names.RULES,
        names.TEAM_SELECT,
        names.ROLE_SELECT,
        names.NEWS,
    ]


def test_role_select_sits_next_to_team_select_with_the_same_access():
    """vezina-fse: opt-in roles by reaction (cogs.role_select)."""
    team_select, role_select = (
        c
        for c in category(SPEC, names.INFORMATION).channels
        if c.name in (names.TEAM_SELECT, names.ROLE_SELECT)
    )
    assert role_select.access == team_select.access
    assert role_select.topic and "🤬" in role_select.topic
    assert "If 🤬 doesn't match what you see, tap it twice." in role_select.topic
    assert can(SPEC, names.ROLE_SELECT, set())
    assert not can(SPEC, names.ROLE_SELECT, set(), "send_messages")
    assert can(SPEC, names.ROLE_SELECT, set(), "add_reactions")
    assert not can(SPEC, names.ROLE_SELECT, set(), "use_external_apps")
    assert not can(SPEC, names.ROLE_SELECT, {ROLES.unverified})
    assert not can(SPEC, names.ROLE_SELECT, {ROLES.exiled})


def test_voice_channels_have_no_text_channel_beside_them():
    """vezina-ll0: the <voice>-text channels left the layout (/setup archives them)."""
    voices = ("vc-chat-1", "vc-chat-2", "gaming-1", "gaming-2", "freaks-1", "freaks-2")
    voice = category(SPEC, names.VOICE)
    assert [(c.name, c.kind) for c in voice.channels] == [(v, "voice") for v in voices]
    assert names.RETIRED_CHANNELS[names.VOICE] == tuple(f"{v}-text" for v in voices)
    assert can(SPEC, "gaming-2", set(), "connect")
    assert not can(SPEC, "gaming-1", {ROLES.unverified})


def test_freaks_voice_channels_only_for_og_blackjack():
    """Only the OG Blackjack role (and moderators) may see and join freaks-1/2;
    the other voice channels stay as public as their category."""
    role = next(r for r in SPEC.roles if r.name == OG_BLACKJACK)
    assert role == RoleSpec(OG_BLACKJACK)  # no permissions, not mentionable, no colour
    voice = category(SPEC, names.VOICE)
    assert names.OG_VOICE_CHANNELS == ("freaks-1", "freaks-2")
    for ch in voice.channels:
        if ch.name in names.OG_VOICE_CHANNELS:
            assert voice.channel_access(ch) == Access(view=(OG_BLACKJACK,))
            assert not can(SPEC, ch.name, set())
            assert can(SPEC, ch.name, {OG_BLACKJACK})
            assert can(SPEC, ch.name, {ROLES.moderator})
            assert not can(SPEC, ch.name, {ROLES.exiled})
            assert not can(SPEC, ch.name, {ROLES.unverified})
        else:
            assert voice.channel_access(ch) == voice.access == Access()
            assert can(SPEC, ch.name, set())
            assert not can(SPEC, ch.name, {ROLES.exiled})


def test_retired_channels_and_categories_are_out_of_the_layout():
    """vezina-ll0: what /setup archives or deletes is nothing the spec still
    has, and the spec carries the lists reconcile reads."""
    assert SPEC.retired_channels == names.RETIRED_CHANNELS
    assert SPEC.retired_categories == names.RETIRED_CATEGORIES
    assert set(names.RETIRED_CATEGORIES) == {"Roles", "News", "Special Zones"}
    categories = {c.name for c in SPEC.categories}
    assert not categories & set(names.RETIRED_CATEGORIES)
    retired = {n for chans in names.RETIRED_CHANNELS.values() for n in chans}
    assert {names.HELP, names.WOMEN_IN_HOCKEY, names.US_POLITICS, names.CA_POLITICS} <= retired
    assert not retired & set(all_channels(SPEC))
    former = {f for formers in names.FORMER_NAMES.values() for f in formers}
    assert not retired & former


def test_overwrites_translation():
    ow = overwrites(Access(view=("A",), read_only=True), ROLES)
    assert "view_channel" in ow[EVERYONE][1]
    assert "send_messages" in ow[EVERYONE][1]
    assert "add_reactions" in ow[EVERYONE][1]
    assert ow["A"] == (frozenset({"view_channel"}), frozenset())
    assert {"view_channel", "send_messages"} <= ow[ROLES.moderator][0]
    assert ow[ROLES.unverified] == (frozenset(), frozenset({"view_channel"}))


def test_overwrites_public_default():
    ow = overwrites(Access(), ROLES)
    assert EVERYONE not in ow
    assert ow[ROLES.moderator] == (frozenset({"view_channel"}), frozenset())


def test_flag_names_are_discord_permissions():
    import discord

    valid = set(discord.Permissions.VALID_FLAGS)
    for cat in SPEC.categories:
        for access in [cat.access, *(cat.channel_access(c) for c in cat.channels)]:
            for allow, deny in overwrites(access, ROLES).values():
                assert allow | deny <= valid


def test_external_apps_denied_where_members_cant_post_and_to_unverified_and_exiled():
    """Denied, user-installed apps answer only ephemerally: no posting through one."""
    flag = "use_external_apps"
    for ch in (names.WELCOME, names.ANNOUNCEMENTS, names.RULES, names.STANDINGS):
        assert not can(SPEC, ch, set(), flag)
        assert not can(SPEC, ch, {ROLES.unverified}, flag)
    assert not can(SPEC, names.EXILE, {ROLES.exiled}, flag)
    assert not can(SPEC, names.TEAM_SELECT, set(), flag)
    feed = names.team_channel(team("TOR"), "feed")
    assert not can(SPEC, feed, {team("TOR").name}, flag)
    # members may still use them where they may post
    assert can(SPEC, names.GENERAL, set(), flag)
    assert can(SPEC, names.team_channel(team("TOR"), "general"), {team("TOR").name}, flag)
    info = overwrites(category(SPEC, names.INFORMATION).access, ROLES)
    assert flag in info[ROLES.unverified][1]
    exile = overwrites(category(SPEC, names.EXILE_CATEGORY).access, ROLES)
    assert flag in exile[ROLES.exiled][1]


def test_settable_overwrites_drops_flags_the_bot_lacks():
    from vezina.layout.spec import settable_overwrites

    mapping = overwrites(Access(read_only=True, unverified=True), ROLES)
    assert settable_overwrites(mapping, None) == (mapping, frozenset())
    everything = frozenset(f for a, d in mapping.values() for f in a | d)
    assert settable_overwrites(mapping, everything) == (mapping, frozenset())
    kept, missing = settable_overwrites(mapping, everything - {"use_external_apps"})
    assert missing == {"use_external_apps"}
    assert all("use_external_apps" not in a | d for a, d in kept.values())
    assert kept[ROLES.unverified] == (frozenset({"view_channel"}), frozenset())
    assert "send_messages" in kept[EVERYONE][1]
    # a role left with nothing to set gets no overwrite
    only = {ROLES.exiled: (frozenset(), frozenset({"use_external_apps"}))}
    assert settable_overwrites(only, frozenset()) == ({}, frozenset({"use_external_apps"}))


def test_home_category():
    assert home_category(SPEC, names.WELCOME) == names.INFORMATION
    assert home_category(SPEC, names.team_channel(team("EDM"), "memes")) == "Edmonton Oilers"
    assert home_category(SPEC, "edm-at-car") is None


def test_unique_channel_names_and_discord_limits():
    channels = all_channels(SPEC)
    assert len(channels) == len(set(channels))
    assert all(len(c.channels) <= 50 for c in SPEC.categories)
    assert len(channels) + len(SPEC.categories) < 500
    assert len(SPEC.roles) < 250


def test_former_names_belong_to_spec_channels_and_name_none_of_them():
    """Every names.FORMER_NAMES entry is on its spec channel or category, and no
    former name is a channel or category the spec still has (/setup would
    rename it away)."""
    specs = {ch.name: ch for c in SPEC.categories for ch in c.channels}
    categories = {c.name: c for c in SPEC.categories}
    owners = {**specs, **categories}
    assert {n: owners[n].former_names for n in names.FORMER_NAMES} == names.FORMER_NAMES
    renamed = [*specs.items(), *categories.items()]
    assert {n: s.former_names for n, s in renamed if s.former_names} == names.FORMER_NAMES
    former = {f for formers in names.FORMER_NAMES.values() for f in formers}
    assert not former & (set(specs) | set(categories))


def test_channel_overwrites_are_the_channels_own():
    rules = channel_overwrites(SPEC, names.RULES)
    memes = channel_overwrites(SPEC, names.FREAKY_MEMES)
    assert rules is not None and memes is not None
    assert "send_messages" in rules[EVERYONE][1]
    assert memes[SPEC.role_names.minor][1] == {"view_channel"}
    assert channel_overwrites(SPEC, "edm-at-car") is None


def test_other_sports_category():
    other_sports = (names.FOOTBALL, names.SOCCER, names.F1, names.PLANES, names.OTHER_SPORTS)
    for channel in other_sports:
        assert home_category(SPEC, channel) == names.OTHER_SPORTS_CATEGORY
        assert can(SPEC, channel, {ROLES.minor}, "send_messages")  # every member
        assert not can(SPEC, channel, {ROLES.unverified})


def test_boarding_is_public_read_only_with_reactions():
    assert home_category(SPEC, names.BOARDING) == names.COMMUNITY
    member = {ROLES.minor}  # minors see it too: only all-ages posts are boarded
    assert can(SPEC, names.BOARDING, member)
    assert can(SPEC, names.BOARDING, member, "add_reactions")
    assert not can(SPEC, names.BOARDING, member, "send_messages")
    assert not can(SPEC, names.BOARDING, {ROLES.unverified})


def test_only_moderators_and_the_bot_may_post_in_news_threads_included():
    """vezina-gcm.5: #news (read-only) denies @everyone every way to post,
    threads included; only the moderator role is allowed back in, and only its
    plain messages (no threads). The bot's own role gets its overwrite when
    materialized (test_materialize_lets_the_bot_post_in_news)."""
    ow = channel_overwrites(SPEC, names.NEWS)
    assert ow is not None
    assert set(SEND_FLAGS) <= ow[EVERYONE][1]
    posters = {role: allow & set(SEND_FLAGS) for role, (allow, _) in ow.items()}
    assert {role: flags for role, flags in posters.items() if flags} == {
        ROLES.moderator: {"send_messages"}
    }


def test_materialize_lets_the_bot_post_in_news():
    ow = channel_overwrites(SPEC, names.NEWS)
    assert ow is not None
    everyone, mod, news, bot = (
        fake_role(EVERYONE),
        fake_role(ROLES.moderator, 1),
        fake_role(ROLES.news, 2),
        fake_role("Vezina", 3),
    )
    roles: Any = {EVERYONE: [everyone], ROLES.moderator: [mod], ROLES.news: [news]}
    result = materialize(ow, roles, bot)
    may_post = [role for role, o in result.items() if any(getattr(o, f) for f in SEND_FLAGS)]
    assert may_post == [mod, bot]
    assert not any(getattr(result[everyone], flag) is not False for flag in SEND_FLAGS)


def test_the_big_payday_is_seen_only_with_the_gambling_role():
    """💰 in #role-select (cogs.role_select) opens the stocks category."""
    gambling = SPEC.role_names.gambling
    assert RoleSpec(gambling) in SPEC.roles  # no permissions, not mentionable
    for channel in (names.THE_BOOKS, names.TICKERS):
        assert can(SPEC, channel, {gambling})
        assert not can(SPEC, channel, set())
        assert can(SPEC, channel, {SPEC.role_names.moderator})
    assert can(SPEC, names.THE_BOOKS, {gambling}, "send_messages")
    assert not can(SPEC, names.TICKERS, {gambling}, "send_messages")  # read-only board
    assert names.STOCKS == "The Big Payday"
