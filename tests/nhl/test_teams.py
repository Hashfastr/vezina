import pytest

from vezina.nhl.teams import (
    BY_ABBREV,
    BY_NHL_ID,
    CONFERENCES,
    DIVISIONS,
    HOME_CITY,
    TEAMS,
    find_team,
    team,
)


def test_32_unique_teams():
    assert len(TEAMS) == 32
    assert len({t.abbrev for t in TEAMS}) == 32


def test_every_team_has_a_home_city():
    # a team missing here silently loses its city in game event locations
    assert set(HOME_CITY) == set(BY_ABBREV)


def test_divisions_and_conferences_balanced():
    assert all(sum(t.division == d for t in TEAMS) == 8 for d in DIVISIONS)
    assert all(sum(t.conference == c for t in TEAMS) == 16 for c in CONFERENCES)


def test_lookup_case_insensitive():
    assert team("tor").name == "Toronto Maple Leafs"
    with pytest.raises(KeyError):
        team("XXX")


def test_derived_names():
    t = team("VGK")
    assert t.slug == "golden-knights"
    assert t.emoji_name == "nhl_vgk"
    assert t.logo_url == (
        "https://www.footylogos.com/sports-assets/logos/"
        "vegas-golden-knights/vegas-golden-knights-logo-footylogos.svg"
    )
    assert t.site == "goldenknights"
    assert team("UTA").site == "utah"


def test_find_team():
    assert find_team("tor") is team("TOR")
    assert find_team(" CHI ") is team("CHI")
    assert find_team("Blackhawks") is team("CHI")
    assert find_team("leafs") is team("TOR")
    assert find_team("Toronto Maple Leafs") is team("TOR")
    assert find_team("New York") is None  # Islanders and Rangers
    assert find_team("xyz") is None
    assert find_team("") is None
    assert find_team(None) is None


def test_rgb():
    assert team("TOR").rgb == (0x00, 0x20, 0x5B)
    assert team("BOS").rgb == (0xFF, 0xB8, 0x1C)


def test_nhl_ids_unique():
    assert len(BY_NHL_ID) == 32
    assert (team("MTL").nhl_id, team("TOR").nhl_id, team("UTA").nhl_id) == (8, 10, 68)


def test_matches_api_standings(nhl_fixture):
    rows = nhl_fixture("standings")["standings"]
    api = {r["teamAbbrev"]["default"]: r["divisionName"] for r in rows}
    assert api == {t.abbrev: t.division for t in TEAMS}


def test_logo_slugs_drop_accents_and_punctuation():
    from vezina.nhl.teams import BY_ABBREV

    assert BY_ABBREV["MTL"].logo_slug == "montreal-canadiens"
    assert BY_ABBREV["STL"].logo_slug == "st-louis-blues"
    assert BY_ABBREV["UTA"].logo_slug == "utah-mammoth"
