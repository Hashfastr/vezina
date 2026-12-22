from vezina.cutover.team_roles import describe_renames, fold, team_role_renames


def renames(roles, mapping=None):
    return {(r.role_id, r.team.abbrev) for r in team_role_renames(roles, mapping or {})}


def test_fold_ignores_case_accents_and_spaces_around():
    assert fold(" Montréal Canadiens ") == "montreal canadiens"


def test_exact_abbrev_or_common_name_matches():
    roles = [(1, "TOR"), (2, "canadiens"), (3, "Golden Knights"), (4, "Leafs"), (5, "Red")]
    assert renames(roles) == {(1, "TOR"), (2, "MTL"), (3, "VGK")}


def test_existing_full_name_role_wins():
    assert renames([(1, "Toronto Maple Leafs"), (2, "Maple Leafs")]) == set()
    assert renames([(1, "Toronto Maple Leafs"), (2, "Leafs")], {2: "TOR"}) == set()


def test_ambiguous_names_need_a_mapping():
    roles = [(1, "Kings"), (2, "LAK")]
    assert renames(roles) == set()
    assert renames(roles, {1: "LAK"}) == {(1, "LAK")}


def test_mapping_beats_a_name_match_and_a_role_is_used_once():
    roles = [(1, "Habs"), (2, "MTL")]
    assert renames(roles, {1: "MTL"}) == {(1, "MTL")}
    assert renames([(1, "Leafs")], {1: "XXX"}) == set()


def test_describe():
    assert "none" in describe_renames([])[0]
    lines = describe_renames(team_role_renames([(1, "Habs")], {1: "MTL"}))
    assert lines[1] == "• @Habs → @Montréal Canadiens"
