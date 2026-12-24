from vezina.nhl.teams import team
from vezina.roles.fix import MemberInfo, RoleInfo, describe_fix, is_news_role, legacy_team, plan_fix

JETS, LEAFS, BRUINS = 10, 11, 12
WPG_ROLE, TOR_ROLE, BOS_ROLE = 100, 101, 102
TEAM_ROLES = {"WPG": WPG_ROLE, "TOR": TOR_ROLE, "BOS": BOS_ROLE}


def roles(*extra):
    return [
        RoleInfo(WPG_ROLE, "Winnipeg Jets", 0x041E42),
        RoleInfo(TOR_ROLE, "Toronto Maple Leafs", 0x00205B),
        RoleInfo(BOS_ROLE, "Boston Bruins", 0xFFB81C),
        RoleInfo(JETS, "Jets"),
        RoleInfo(LEAFS, "leafs"),
        RoleInfo(BRUINS, "BOS"),
        *extra,
    ]


def test_legacy_team_names():
    assert legacy_team("Jets") == team("WPG")
    assert legacy_team("maple leafs") == team("TOR")
    assert legacy_team("Habs") == team("MTL")
    assert legacy_team("Montreal Canadiens") == team("MTL")  # accentless duplicate
    assert legacy_team("Montréal Canadiens") is None  # Vezina's own role
    assert legacy_team("Winnipeg Jets") is None
    assert legacy_team("gooner kings") is None


def test_news_roles():
    assert is_news_role("Bruins News")
    assert is_news_role("leafsnews")
    assert not is_news_role("News Feed")
    assert not is_news_role("Newsies")


def test_plan_moves_members_and_deletes_roles():
    members = [
        MemberInfo(1, frozenset({JETS})),  # moved to WPG
        MemberInfo(2, frozenset({LEAFS, BOS_ROLE})),  # keeps Bruins, loses Leafs
        MemberInfo(3, frozenset({JETS, LEAFS})),  # ambiguous: left alone
        MemberInfo(4, frozenset({BRUINS}), unverified=True),  # onboarding: left alone
        MemberInfo(5, frozenset({JETS}), bot=True),
    ]
    news = RoleInfo(50, "Jets News")
    p = plan_fix(roles(news, RoleInfo(51, "Swayman lover", 0xFFEE8C)), members, TEAM_ROLES)
    assert {rid: t.abbrev for rid, (_, t) in p.legacy.items()} == {
        JETS: "WPG",
        LEAFS: "TOR",
        BRUINS: "BOS",
    }
    assert [(m.member_id, m.add and m.add.abbrev, m.remove) for m in p.moves] == [
        (1, "WPG", (JETS,)),
        (2, None, (LEAFS,)),
    ]
    assert set(p.skipped) == {3, 4}
    # Jets/Leafs/BOS are still held by members left alone: kept
    assert p.delete == [news]
    text = "\n".join(describe_fix(p))
    assert "@Jets → @Winnipeg Jets" in text and "Legacy roles kept" in text


def test_colored_protected_and_blocked_roles_are_ignored():
    rs = [
        RoleInfo(1, "Jets", 0xFF0000),  # colored: someone's custom role
        RoleInfo(2, "Team News"),  # defined by the layout
        RoleInfo(3, "Flames News", editable=False),
    ]
    p = plan_fix(rs, [], {}, protected=["Team News"])
    assert p.legacy == {} and p.delete == [] and p.blocked == [rs[2]]
    assert p.empty


def test_missing_team_role_skips_member():
    p = plan_fix([RoleInfo(1, "Ducks")], [MemberInfo(9, frozenset({1}))], {})
    assert p.moves == [] and "run /setup" in p.skipped[9] and p.delete == []


def test_protected_ids_are_never_touched_whatever_their_name():
    """A configured moderator role is matched by ID: a second one named like a
    legacy team role or a news role stays."""
    rs = [RoleInfo(1, "Jets"), RoleInfo(2, "Jets News"), RoleInfo(3, "Flames News")]
    p = plan_fix(rs, [MemberInfo(9, frozenset({1}))], TEAM_ROLES, protected_ids=[1, 2])
    assert p.legacy == {} and p.moves == []
    assert [r.name for r in p.delete] == ["Flames News"]
