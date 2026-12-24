from vezina import names
from vezina.config import Config
from vezina.layout.reconcile import (
    CreateCategory,
    CreateChannel,
    CreateRole,
    GuildSnapshot,
    MoveChannel,
    SyncOverwrites,
    SyncRoleColour,
    SyncRolePermissions,
    reconcile,
)
from vezina.layout.spec import ChannelKind, build_spec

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


def test_never_deletes():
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
