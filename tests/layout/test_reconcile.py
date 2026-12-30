from vezina import names
from vezina.config import Config
from vezina.layout.reconcile import (
    ArchiveChannel,
    CreateCategory,
    CreateChannel,
    CreateRole,
    DeleteCategory,
    GuildSnapshot,
    MoveChannel,
    RenameCategory,
    RenameChannel,
    SyncOverwrites,
    SyncRoleColour,
    SyncRoleMentionable,
    SyncRolePermissions,
    reconcile,
)
from vezina.layout.spec import ChannelKind, build_spec, overwrites

SPEC = build_spec(Config())


def full_snapshot() -> GuildSnapshot:
    categories: dict[str, dict[str, ChannelKind]] = {
        c.name: {ch.name: ch.kind for ch in c.channels} for c in SPEC.categories
    }
    locations: dict[str, str | None] = {
        ch: cat for cat, chans in categories.items() for ch in chans
    }
    return GuildSnapshot({r.name for r in SPEC.roles}, categories, locations)


def kinds(actions) -> list[str]:
    return [type(a).__name__ for a in actions]


def test_empty_snapshot_creates_everything_in_order():
    actions = reconcile(SPEC, GuildSnapshot())
    n_roles, n_cats = len(SPEC.roles), len(SPEC.categories)
    n_chans = sum(len(c.channels) for c in SPEC.categories)
    assert kinds(actions) == (
        ["CreateRole"] * n_roles
        + ["SyncRolePermissions"]  # the moderator role's permissions, once created
        + ["CreateCategory"] * n_cats
        + ["CreateChannel"] * n_chans
    )
    first_channel = actions[n_roles + 1 + n_cats]
    assert isinstance(first_channel, CreateChannel)
    assert first_channel.name == names.WELCOME
    assert first_channel.category == names.INFORMATION


def test_full_snapshot_only_syncs_overwrites():
    actions = reconcile(SPEC, full_snapshot())
    assert actions
    assert all(isinstance(a, SyncOverwrites) for a in actions)


def test_misplaced_channel_is_moved():
    snap = full_snapshot()
    snap.locations["rules"] = names.ARCHIVE
    actions = reconcile(SPEC, snap)
    [move] = [a for a in actions if not isinstance(a, SyncOverwrites)]
    assert isinstance(move, MoveChannel)
    assert (move.name, move.category) == ("rules", names.INFORMATION)
    assert move.overwrites  # set in the same edit: no SyncOverwrites for it
    assert not [a for a in actions if isinstance(a, SyncOverwrites) and a.name == "rules"]


def test_uncategorised_channel_is_moved():
    snap = full_snapshot()
    snap.locations["food"] = None
    moves = [a for a in reconcile(SPEC, snap) if isinstance(a, MoveChannel)]
    assert [(m.name, m.category) for m in moves] == [("food", names.COMMUNITY)]


def test_other_sports_moves_from_community_to_its_own_category():
    """An install from before the Other Sports category: #other-sports keeps its
    history, moved, not recreated."""
    snap = full_snapshot()
    snap.locations[names.OTHER_SPORTS] = names.COMMUNITY
    moves = [a for a in reconcile(SPEC, snap) if isinstance(a, MoveChannel)]
    assert [(m.name, m.category) for m in moves] == [
        (names.OTHER_SPORTS, names.OTHER_SPORTS_CATEGORY)
    ]


def test_missing_pieces_created_and_extras_ignored():
    snap = full_snapshot()
    snap.roles.discard("Boston Bruins")
    snap.roles.add("Some Custom Role")
    del snap.categories[names.STAFF]
    for ch in (names.MOD_REPORTS, names.MOD_APPROVALS):
        del snap.locations[ch]
    snap.locations["edm-at-car"] = names.GAMES
    actions = reconcile(SPEC, snap)
    created = [a for a in actions if not isinstance(a, SyncOverwrites)]
    assert [type(a) for a in created] == [CreateRole, CreateCategory, CreateChannel, CreateChannel]
    assert created[0].name == "Boston Bruins"
    assert created[1].name == names.STAFF
    assert {a.name for a in created[2:]} == {names.MOD_REPORTS, names.MOD_APPROVALS}
    assert all(a.name != "edm-at-car" for a in actions)


def test_never_deletes_what_the_layout_never_had():
    snap = full_snapshot()
    snap.categories["Old"] = {"old-chat": "text"}
    snap.locations["old-chat"] = "Old"
    for action in reconcile(SPEC, snap) + reconcile(SPEC, GuildSnapshot()):
        assert "Delete" not in type(action).__name__
        assert action.name not in {"Old", "old-chat"}


def test_role_permissions_only_added_when_missing():
    moderator = SPEC.roles[0]
    assert moderator.permissions
    snap = full_snapshot()
    snap.role_perms[moderator.name] = frozenset({"manage_messages"})
    [sync] = [a for a in reconcile(SPEC, snap) if isinstance(a, SyncRolePermissions)]
    assert sync == SyncRolePermissions(moderator.name, frozenset(moderator.permissions))
    snap.role_perms[moderator.name] = frozenset(moderator.permissions) | {"kick_members"}
    assert not [a for a in reconcile(SPEC, snap) if isinstance(a, SyncRolePermissions)]


def test_role_colours_synced_only_for_roles_the_spec_colours():
    by_name = {r.name: r for r in SPEC.roles}
    tor = by_name["Toronto Maple Leafs"]
    plain = next(r for r in SPEC.roles if not r.color)
    snap = full_snapshot()
    snap.role_colours.update({r.name: r.color for r in SPEC.roles})
    assert not [a for a in reconcile(SPEC, snap) if isinstance(a, SyncRoleColour)]
    snap.role_colours[tor.name] = 0xFFFFFF  # recoloured by hand
    snap.role_colours[plain.name] = 0x123456  # no spec colour: left alone
    recolours = [a for a in reconcile(SPEC, snap) if isinstance(a, SyncRoleColour)]
    assert recolours == [SyncRoleColour(tor.name, tor.color)]


def stocks_snapshot_under(former: str, category: str = names.STOCKS) -> GuildSnapshot:
    """A full snapshot whose #the-books still has a former name, in `category`."""
    snap = full_snapshot()
    del snap.categories[names.STOCKS][names.THE_BOOKS]
    del snap.locations[names.THE_BOOKS]
    snap.categories.setdefault(category, {})[former] = "text"
    snap.locations[former] = category
    return snap


def test_channel_under_a_former_name_in_its_category_is_renamed_in_place():
    """vezina-ftg: the old #the-books is renamed, never created a second time."""
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    actions = reconcile(SPEC, stocks_snapshot_under(former))
    [rename] = [a for a in actions if not isinstance(a, SyncOverwrites)]
    assert isinstance(rename, RenameChannel)
    assert (rename.former_name, rename.name, rename.category) == (
        former,
        names.THE_BOOKS,
        names.STOCKS,
    )
    stocks = next(c for c in SPEC.categories if c.name == names.STOCKS)
    [spec] = [ch for ch in stocks.channels if ch.name == names.THE_BOOKS]
    assert rename.overwrites == overwrites(stocks.channel_access(spec), SPEC.role_names)


def test_former_name_outside_the_category_is_not_renamed():
    """A namesake elsewhere (say, a team's own old channel) isn't taken over:
    the channel is created."""
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    actions = reconcile(SPEC, stocks_snapshot_under(former, names.COMMUNITY))
    assert not [a for a in actions if isinstance(a, RenameChannel)]
    [create] = [a for a in actions if isinstance(a, CreateChannel)]
    assert (create.name, create.category) == (names.THE_BOOKS, names.STOCKS)


def test_former_name_is_left_alone_once_the_channel_has_its_name():
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    snap = full_snapshot()
    snap.categories[names.STOCKS][former] = "text"
    snap.locations[former] = names.STOCKS
    actions = reconcile(SPEC, snap)
    assert all(isinstance(a, SyncOverwrites) for a in actions)
    assert former not in {a.name for a in actions}


def test_category_under_a_former_name_is_renamed_with_its_channels_in_place():
    """The Stocks category became The Big Payday: renamed, its channels kept
    (synced where they are, not moved or created)."""
    [former] = names.FORMER_NAMES[names.STOCKS]
    snap = full_snapshot()
    snap.categories[former] = snap.categories.pop(names.STOCKS)
    for channel in snap.categories[former]:
        snap.locations[channel] = former
    actions = reconcile(SPEC, snap)
    [rename] = [a for a in actions if not isinstance(a, SyncOverwrites)]
    stocks = next(c for c in SPEC.categories if c.name == names.STOCKS)
    assert rename == RenameCategory(
        former, names.STOCKS, overwrites(stocks.access, SPEC.role_names)
    )
    synced = {a.name for a in actions if isinstance(a, SyncOverwrites) and not a.is_category}
    assert {names.THE_BOOKS, names.TICKERS} <= synced


def test_a_former_category_name_is_left_alone_once_the_category_has_its_name():
    [former] = names.FORMER_NAMES[names.STOCKS]
    snap = full_snapshot()
    snap.categories[former] = {}
    assert all(isinstance(a, SyncOverwrites) for a in reconcile(SPEC, snap))


def test_unmentionable_spec_mentionable_roles_are_made_mentionable_only():
    """vezina-gcm.5 (V-11): an existing team role is made mentionable; a role
    the spec leaves unmentionable (minor) is never touched either way."""
    tor = "Toronto Maple Leafs"
    snap = full_snapshot()
    assert not [a for a in reconcile(SPEC, snap) if isinstance(a, SyncRoleMentionable)]
    snap.unmentionable.update({tor, Config().roles.minor})
    synced = [a for a in reconcile(SPEC, snap) if isinstance(a, SyncRoleMentionable)]
    assert synced == [SyncRoleMentionable(tor)]


def put(snap: GuildSnapshot, name: str, category: str, kind: ChannelKind = "text") -> None:
    """Place channel `name` in `category` (taking it out of wherever it was)."""
    old = snap.locations.get(name)
    if old is not None:
        del snap.categories[old][name]
    snap.categories.setdefault(category, {})[name] = kind
    snap.locations[name] = category


def test_news_feed_is_renamed_and_moved_from_news_in_one_action():
    """vezina-ll0: #news-feed in News becomes #news in Information, the same
    channel (one edit), and News is deleted after it."""
    snap = full_snapshot()
    del snap.categories[names.INFORMATION][names.NEWS]
    del snap.locations[names.NEWS]
    [former] = names.FORMER_NAMES[names.NEWS]
    put(snap, former, names.NEWS_CATEGORY)
    actions = reconcile(SPEC, snap)
    rename, delete = [a for a in actions if not isinstance(a, SyncOverwrites)]
    info = next(c for c in SPEC.categories if c.name == names.INFORMATION)
    [spec] = [ch for ch in info.channels if ch.name == names.NEWS]
    assert rename == RenameChannel(
        former,
        names.NEWS,
        names.INFORMATION,
        overwrites(info.channel_access(spec), SPEC.role_names),
        former_category=names.NEWS_CATEGORY,
    )
    assert delete == DeleteCategory(names.NEWS_CATEGORY)
    assert actions[-1] == delete


def test_news_feed_elsewhere_is_not_taken_over():
    """Only the News category's #news-feed (or one already in Information) is
    renamed: a namesake in another category isn't."""
    snap = full_snapshot()
    del snap.categories[names.INFORMATION][names.NEWS]
    del snap.locations[names.NEWS]
    [former] = names.FORMER_NAMES[names.NEWS]
    put(snap, former, names.STAFF)
    actions = reconcile(SPEC, snap)
    assert not [a for a in actions if isinstance(a, RenameChannel)]
    [create] = [a for a in actions if isinstance(a, CreateChannel)]
    assert (create.name, create.category) == (names.NEWS, names.INFORMATION)


def test_select_channels_move_to_information_and_roles_is_deleted_last():
    snap = full_snapshot()
    for name in (names.TEAM_SELECT, names.ROLE_SELECT):
        put(snap, name, names.ROLES_CATEGORY)
    actions = reconcile(SPEC, snap)
    changes = [a for a in actions if not isinstance(a, SyncOverwrites)]
    info = next(c for c in SPEC.categories if c.name == names.INFORMATION)
    moved = [
        MoveChannel(
            ch.name, names.INFORMATION, overwrites(info.channel_access(ch), SPEC.role_names)
        )
        for ch in info.channels
        if ch.name in (names.TEAM_SELECT, names.ROLE_SELECT)
    ]
    assert changes == [*moved, DeleteCategory(names.ROLES_CATEGORY)]
    assert actions[-1] == DeleteCategory(names.ROLES_CATEGORY)


def test_retired_text_channels_in_their_old_category_are_archived_before_deletes():
    """vezina-ll0: #help, the politics and women's channels and the voice
    channels' text chats are archived (never deleted); a namesake elsewhere and
    a voice channel under a retired name are left alone."""
    snap = full_snapshot()
    put(snap, names.HELP, names.INFORMATION)
    for name in (names.US_POLITICS, names.CA_POLITICS, names.WOMEN_IN_HOCKEY):
        put(snap, name, names.SPECIAL_ZONES)
    put(snap, "gaming-1-text", names.VOICE)
    put(snap, "vc-chat-1-text", names.VOICE, "voice")  # not a text channel
    put(snap, "gaming-2-text", names.STAFF)  # a namesake elsewhere
    actions = reconcile(SPEC, snap)
    retired = [a for a in actions if isinstance(a, (ArchiveChannel, DeleteCategory))]
    assert retired == [
        ArchiveChannel(names.HELP, names.INFORMATION),
        ArchiveChannel(names.US_POLITICS, names.SPECIAL_ZONES),
        ArchiveChannel(names.CA_POLITICS, names.SPECIAL_ZONES),
        ArchiveChannel(names.WOMEN_IN_HOCKEY, names.SPECIAL_ZONES),
        ArchiveChannel("gaming-1-text", names.VOICE),
        DeleteCategory(names.SPECIAL_ZONES),
    ]
    assert actions[-len(retired) :] == retired


def test_retired_category_without_channels_is_deleted_and_a_layout_without_them_isnt_touched():
    snap = full_snapshot()
    snap.categories[names.NEWS_CATEGORY] = {}
    assert [a for a in reconcile(SPEC, snap) if not isinstance(a, SyncOverwrites)] == [
        DeleteCategory(names.NEWS_CATEGORY)
    ]
    assert all(isinstance(a, SyncOverwrites) for a in reconcile(SPEC, full_snapshot()))
