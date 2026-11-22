import pytest

from vezina.nhl.teams import CONFERENCES, DIVISIONS, TEAMS, by_conference, by_division, team


def test_32_unique_teams():
    assert len(TEAMS) == 32
    assert len({t.abbrev for t in TEAMS}) == 32


def test_divisions_and_conferences_balanced():
    assert all(len(by_division(d)) == 8 for d in DIVISIONS)
    assert all(len(by_conference(c)) == 16 for c in CONFERENCES)


def test_lookup_case_insensitive():
    assert team("tor").name == "Toronto Maple Leafs"
    with pytest.raises(KeyError):
        team("XXX")


def test_derived_names():
    t = team("VGK")
    assert t.slug == "golden-knights"
    assert t.emoji_name == "nhl_vgk"
    assert t.logo_url.endswith("/VGK_light.svg")


def test_matches_api_standings(nhl_fixture):
    rows = nhl_fixture("standings")["standings"]
    api = {r["teamAbbrev"]["default"]: r["divisionName"] for r in rows}
    assert api == {t.abbrev: t.division for t in TEAMS}
