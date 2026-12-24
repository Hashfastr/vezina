import itertools
import random

import pytest

from vezina.nhl.teams import TEAMS
from vezina.roles.order import (
    HIERARCHY_PERMS,
    RoleInfo,
    describe_order,
    hierarchy_changes,
    plan_role_order,
    with_permissions,
)

TEAM_NAMES = [t.name for t in TEAMS]
MOD = frozenset({"manage_guild", "manage_messages", "moderate_members"})


def stack(*specs):
    """RoleInfos from top to bottom, then @everyone. A spec is a name or a
    (name, dict of RoleInfo fields) pair; ids count up from 1."""
    out = []
    n = len(specs)
    for i, spec in enumerate(specs):
        name, kw = (spec, {}) if isinstance(spec, str) else spec
        out.append(RoleInfo(i + 1, name, position=n - i, **kw))
    out.append(RoleInfo(999, "@everyone", position=0, is_default=True))
    return out


def plan(
    roles, admin="Bettmens", moderators=("Moderator",), bot="Vezina", extra_pinned=frozenset()
):
    by_name = {r.name: r for r in roles}
    return plan_role_order(
        roles,
        bot_top_id=by_name[bot].id,
        admin_name=admin,
        moderator_ids=frozenset(by_name[m].id for m in moderators if m in by_name),
        team_names=TEAM_NAMES,
        extra_pinned=extra_pinned,
    )


def names(roles):
    return [r.name for r in roles]


def test_full_order_below_the_bot():
    roles = stack(
        ("Owner", {"permissions": frozenset({"administrator"})}),
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Moderator", {"colour": 0x2ECC71, "permissions": MOD}),
        ("Vezina", {"managed": True, "is_bot_role": True}),
        "Unverified",
        ("fantasy", {"colour": 0x99AAB5}),
        ("Winnipeg Jets", {"colour": 1}),
        ("Server Booster", {"colour": 0xF47FFF, "managed": True, "is_booster": True}),
        "Junior",
        ("Anaheim Ducks", {"colour": 2}),
        ("Team Moderator", {"colour": 0x95A5A6}),
        ("Boston Bruins", {"colour": 3}),
    )
    p = plan(roles)
    assert names(p.target) == [
        "Owner",
        "Bettmens",
        "Moderator",
        "Vezina",
        "Server Booster",
        "Anaheim Ducks",
        "Boston Bruins",
        "Winnipeg Jets",
        "fantasy",  # other coloured roles keep their relative order
        "Team Moderator",
        "Unverified",  # uncoloured roles keep theirs
        "Junior",
    ]
    assert p.changed and p.notes == [] and p.pinned == ()
    # only roles below the bot get positions: 1 is just above @everyone
    by_id = {r.id: r.name for r in roles}
    assert {by_id[i]: pos for i, pos in p.positions.items()} == {
        "Server Booster": 8,
        "Anaheim Ducks": 7,
        "Boston Bruins": 6,
        "Winnipeg Jets": 5,
        "fantasy": 4,
        "Team Moderator": 3,
        "Unverified": 2,
        "Junior": 1,
    }
    assert "@Anaheim Ducks … @Winnipeg Jets (3 roles, A→Z)" in "\n".join(describe_order(p))


def test_already_ordered_is_empty():
    roles = stack(
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Moderator", {"permissions": MOD}),
        ("Vezina", {"is_bot_role": True}),
        ("Anaheim Ducks", {"colour": 2}),
        "Unverified",
    )
    p = plan(roles)
    assert p.empty and not p.changed and p.notes == []
    assert "already as planned" in describe_order(p)[0]


def test_admin_and_moderator_below_the_bot_are_notes_not_moves():
    roles = stack(
        ("Vezina", {"is_bot_role": True}),
        ("Anaheim Ducks", {"colour": 2}),
        ("Moderator", {"permissions": MOD}),
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
    )
    p = plan(roles)
    notes = "\n".join(p.notes)
    assert "Drag @Bettmens above @Vezina" in notes
    assert "Drag @Moderator above @Vezina" in notes
    assert "Drag @Bettmens above @Moderator" in notes
    # both moderate by rank: pinned, so nothing moves
    assert not p.changed
    assert {r.name for r in p.pinned} == {"Moderator", "Bettmens"}


def test_every_moderator_role_is_ordered_and_noted_as_a_moderator_role():
    """A second moderator role (`[roles] moderator_ids`) belongs with the first,
    above the bot: below it, it gets the same notes."""
    roles = stack(
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Moderator", {"colour": 0x2ECC71}),
        ("Vezina", {"is_bot_role": True}),
        ("Anaheim Ducks", {"colour": 2}),
        ("Senior Mods", {"colour": 0x123456}),
    )
    p = plan(roles, moderators=("Moderator", "Senior Mods"))
    assert "⚠️ Drag @Senior Mods above @Vezina yourself (Server Settings → Roles)." in p.notes
    assert not any("Drag @Moderator" in n for n in p.notes)
    # below the bot, it still sits above the team roles: it's a moderator role
    assert names(p.target)[3:] == ["Senior Mods", "Anaheim Ducks"]
    roles = stack(
        ("Moderator", {"colour": 0x2ECC71}),
        ("Senior Mods", {"colour": 0x123456}),
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Vezina", {"is_bot_role": True}),
    )
    notes = plan(roles, moderators=("Moderator", "Senior Mods")).notes
    assert "⚠️ Drag @Bettmens above @Moderator yourself." in notes
    assert "⚠️ Drag @Bettmens above @Senior Mods yourself." in notes


def test_missing_admin_role_is_noted():
    roles = stack(("Vezina", {"is_bot_role": True}), "a")
    p = plan(roles)
    assert any("No @Bettmens role" in n for n in p.notes)
    assert not any("Bettmens" in n for n in plan(roles, admin="").notes)


def test_roles_between_admin_and_bot_that_belong_lower_are_noted():
    roles = stack(
        ("Above", {"colour": 5}),
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Boston Bruins", {"colour": 3}),
        ("Helper", {"permissions": frozenset({"kick_members"})}),
        ("Moderator", {"permissions": MOD}),
        ("Vezina", {"is_bot_role": True}),
    )
    notes = plan(roles).notes
    assert "⚠️ Drag @Boston Bruins below @Vezina yourself." in notes
    assert any("Drag @Helper below @Vezina" in n and "Kick Members" in n for n in notes)
    assert not any("Above" in n or "Moderator" in n for n in notes)  # above Bettmens: untouched


def test_no_admin_above_the_bot_means_no_drag_below_notes():
    roles = stack(
        ("Owner", {"colour": 5, "permissions": frozenset({"administrator"})}),
        ("Boston Bruins", {"colour": 3}),
        ("Vezina", {"is_bot_role": True}),
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
    )
    assert not any("below @Vezina" in n for n in plan(roles).notes)
    assert not any("below @Vezina" in n for n in plan(roles[1:], admin="").notes)


def test_member_top_role_without_permissions_is_pinned():
    """Helper (Kick Members) under Boston Bruins: a member holding both has
    Bruins as top role, so moving Bruins above Unverified would let them kick
    Unverified members."""
    roles = stack(
        ("Vezina", {"is_bot_role": True}),
        "Unverified",
        ("Boston Bruins", {"colour": 3}),
        ("Helper", {"permissions": frozenset({"kick_members"})}),
    )
    assert names(plan(roles, admin="").target)[1:3] == ["Boston Bruins", "Unverified"]
    bruins = next(r.id for r in roles if r.name == "Boston Bruins")
    p = plan(roles, admin="", extra_pinned=frozenset({bruins}))
    assert not p.changed and names(p.pinned) == ["Boston Bruins", "Helper"]
    assert any(
        "@Boston Bruins stays where it is: it is the top role of members" in n for n in p.notes
    )
    ids = [r.id for r in p.current]
    moved = [ids[0], ids[2], ids[1], ids[3]]
    (change,) = hierarchy_changes(ids, moved, {}, extra_pinned=[bruins])
    assert change.role_id == bruins


def test_everyone_with_hierarchy_permissions_moves_nothing():
    roles = stack(
        ("Vezina", {"is_bot_role": True}),
        "Unverified",
        ("Boston Bruins", {"colour": 3, "permissions": frozenset({"send_messages"})}),
    )
    roles[-1] = RoleInfo(999, "@everyone", is_default=True, permissions=frozenset({"kick_members"}))
    p = plan(roles, admin="")
    assert not p.changed and names(p.strip) == ["Boston Bruins"]
    assert any("@everyone has Kick Members" in n for n in p.notes)


def test_only_team_roles_are_compacted():
    roles = stack(
        ("Vezina", {"is_bot_role": True}),
        "zeta",
        ("Boston Bruins", {"colour": 3}),
        ("alpha", {"colour": 1}),
        ("beta", {"colour": 1}),
        ("gamma", {"colour": 1}),
    )
    lines = describe_order(plan(roles, admin=""))
    assert lines[1:] == ["• @Boston Bruins", "• @alpha", "• @beta", "• @gamma", "• @zeta"]


def test_team_role_permissions_are_stripped_then_it_moves():
    roles = stack(
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Vezina", {"is_bot_role": True}),
        "plain",
        (
            "Boston Bruins",
            {"colour": 3, "permissions": frozenset({"kick_members", "send_messages"})},
        ),
    )
    p = plan(roles)
    assert names(p.strip) == ["Boston Bruins"]
    assert names(p.target)[2:] == ["Boston Bruins", "plain"]  # not pinned: it loses Kick
    assert "• @Boston Bruins: Kick Members, Send Messages" in describe_order(p)


def test_team_role_above_the_bot_with_permissions_is_a_note():
    roles = stack(
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Boston Bruins", {"colour": 3, "permissions": frozenset({"send_messages"})}),
        ("Vezina", {"is_bot_role": True}),
    )
    p = plan(roles)
    assert p.strip == ()
    assert any("Remove every permission from @Boston Bruins" in n for n in p.notes)


def test_privileged_role_below_the_bot_is_pinned_and_noted():
    roles = stack(
        ("Bettmens", {"permissions": frozenset({"administrator"})}),
        ("Vezina", {"is_bot_role": True}),
        ("Boston Bruins", {"colour": 3}),
        "plain",
        ("OtherBot", {"managed": True, "permissions": frozenset({"ban_members"})}),
        ("Anaheim Ducks", {"colour": 2}),
        ("coloured", {"colour": 9}),
    )
    p = plan(roles)
    # teams can't cross OtherBot: each side is sorted on its own
    assert names(p.target)[2:] == [
        "Boston Bruins",
        "plain",
        "OtherBot",
        "Anaheim Ducks",
        "coloured",
    ]
    assert names(p.pinned) == ["OtherBot"]
    assert any("@OtherBot stays where it is" in n and "Ban Members" in n for n in p.notes)


def test_pinned_role_in_place_gets_no_note():
    roles = stack(
        ("Vezina", {"is_bot_role": True}),
        ("Boston Bruins", {"colour": 3}),
        ("OtherBot", {"colour": 1, "permissions": frozenset({"kick_members"})}),
        "plain",
    )
    p = plan(roles, admin="")
    assert names(p.pinned) == ["OtherBot"] and p.notes == []


def test_no_bot_role_means_no_plan():
    roles = stack("a", "b")
    p = plan_role_order(
        roles, bot_top_id=12345, admin_name="", moderator_ids=frozenset(), team_names=TEAM_NAMES
    )
    assert not p.changed and "wasn't found" in p.notes[0]


def test_bot_top_role_other_than_its_own_role():
    roles = stack(
        ("BotStaff", {"permissions": frozenset({"manage_roles"})}),
        ("Boston Bruins", {"colour": 3}),
        ("Vezina", {"is_bot_role": True, "managed": True}),
    )
    p = plan(roles, admin="", bot="BotStaff")
    assert names(p.target) == ["BotStaff", "Vezina", "Boston Bruins"]


def test_ties_in_position_break_by_id_like_discord():
    roles = [
        RoleInfo(5, "Vezina", position=3, is_bot_role=True),
        RoleInfo(2, "older", position=1),
        RoleInfo(7, "newer", position=1),
    ]
    p = plan_role_order(
        roles, bot_top_id=5, admin_name="", moderator_ids=frozenset(), team_names=()
    )
    assert names(p.current) == ["Vezina", "older", "newer"]


# --- hierarchy_changes --------------------------------------------------------


def test_hierarchy_changes_reports_gained_and_lost():
    perms = {1: frozenset({"kick_members"}), 2: frozenset(), 3: frozenset()}
    assert hierarchy_changes([1, 2, 3], [1, 3, 2], perms) == []
    (change,) = hierarchy_changes([1, 2, 3], [2, 1, 3], perms)
    assert change.role_id == 1 and change.lost == {2} and change.gained == frozenset()
    (change,) = hierarchy_changes([2, 1, 3], [1, 2, 3], perms)
    assert change.gained == {2}


def test_hierarchy_changes_ignores_unprivileged_roles():
    perms = {1: frozenset({"manage_messages", "send_messages"}), 2: frozenset()}
    assert hierarchy_changes([1, 2], [2, 1], perms) == []


@pytest.mark.parametrize("flag", sorted(HIERARCHY_PERMS))
def test_every_hierarchy_permission_counts(flag):
    perms = {1: frozenset({flag}), 2: frozenset()}
    assert len(hierarchy_changes([1, 2], [2, 1], perms)) == 1


def test_hierarchy_changes_needs_the_same_roles():
    with pytest.raises(ValueError):
        hierarchy_changes([1, 2], [1, 3], {})


def random_guild(rng: random.Random, n: int) -> list[RoleInfo]:
    pool = ["Bettmens", "Moderator", *TEAM_NAMES[:6], "a", "b", "c", "d", "e"]
    names_ = rng.sample(pool, k=min(n, len(pool)))
    roles = [RoleInfo(100, "Vezina", is_bot_role=True)]
    for i, name in enumerate(names_):
        perms: set[str] = set()
        if rng.random() < 0.25:
            perms.add(rng.choice(sorted(HIERARCHY_PERMS)))
        if rng.random() < 0.3:
            perms.add("send_messages")
        roles.append(
            RoleInfo(
                i + 1,
                name,
                colour=rng.choice([0, 0, 0x123456]),
                permissions=frozenset(perms),
                is_booster=name == "e",
            )
        )
    rng.shuffle(roles)
    return [r.__class__(**{**r.__dict__, "position": len(roles) - i}) for i, r in enumerate(roles)]


@pytest.mark.parametrize("seed", range(200))
def test_plans_never_change_who_outranks_whom(seed):
    """Whatever the server looks like, the planned order keeps every
    privileged role's outranked set (with the team roles stripped first)."""
    rng = random.Random(seed)
    roles = random_guild(rng, rng.randint(2, 13))
    extra = frozenset(r.id for r in roles if rng.random() < 0.15)
    p = plan(roles, moderators=("Moderator",), extra_pinned=extra)
    after_strip = {
        r.id: r.permissions for r in with_permissions(p.current, (r.id for r in p.strip))
    }
    before = [r.id for r in p.current]
    after = [r.id for r in p.target]
    assert hierarchy_changes(before, after, after_strip, extra) == []
    # roles at or above the bot never move
    bot = before.index(100)
    assert after[: bot + 1] == before[: bot + 1]
    # and the result is stable
    again = plan(
        [
            r.__class__(**{**r.__dict__, "position": len(after) - i})
            for i, r in enumerate(with_permissions(p.target, (r.id for r in p.strip)))
        ],
        extra_pinned=extra,
    )
    assert not again.changed


def test_unpinned_orders_are_sorted_fully():
    """Without privileged roles below the bot, every permutation sorts the same."""
    base = [
        ("Server Booster", {"colour": 1, "is_booster": True}),
        ("Anaheim Ducks", {"colour": 2}),
        ("Boston Bruins", {"colour": 3}),
        ("x", {"colour": 4}),
        "y",
    ]
    results = set()
    for perm in itertools.permutations(base):
        roles = stack(("Vezina", {"is_bot_role": True}), *perm)
        p = plan(roles, admin="")
        results.add(tuple(names(p.target)[1:4]))
    assert results == {("Server Booster", "Anaheim Ducks", "Boston Bruins")}
