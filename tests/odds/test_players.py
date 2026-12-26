"""vezina.odds.players: bookmakers' player names matched to the NHL's rosters
(recorded /roster/<team>/current of TOR, DET and VAN, 2026-12-26)."""

import pytest

from vezina.contracts.players import parse_roster
from vezina.odds.players import is_goalie, match_player


@pytest.fixture
def game(nhl_fixture):
    """TOR @ DET's players."""
    return parse_roster(nhl_fixture("roster_TOR"), "TOR") + parse_roster(
        nhl_fixture("roster_DET"), "DET"
    )


@pytest.mark.parametrize(
    ("name", "nhl_id"),
    [
        ("Auston Matthews", 8479318),
        ("auston  MATTHEWS", 8479318),
        ("JT Compher", 8477456),  # the NHL writes J.T.
        ("J.T. Compher", 8477456),
        ("Michael Brandsegg-Nygard", 8484794),  # Brandsegg-Nygård
        ("Mike Brandsegg Nygård", 8484794),  # a short first name, no hyphen
        ("Nathan Danielson", 8484160),  # the NHL writes Nate
        ("Zach MacEwen", 8479772),  # ... Zack
        ("Alexander DeBrincat", 8479337),  # ... Alex
        ("A. Matthews", 8479318),  # an initial
        ("Albert Johansson", 8481607),
        ("Sergei Bobrovsky", 8475683),
    ],
)
def test_names_match_one_player(game, name, nhl_id):
    player = match_player(name, game)
    assert player is not None and player.nhl_id == nhl_id


@pytest.mark.parametrize(
    "name",
    [
        "A. Johansson",  # Albert or Anton: never a guess
        "Willy Nylander",  # not a known short form of William
        "Connor McDavid",  # not in this game
        "Matthews",  # a last name alone
        "",
    ],
)
def test_ambiguous_or_unknown_names_match_no_one(game, name):
    assert match_player(name, game) is None


def test_two_players_of_one_name_match_no_one(nhl_fixture):
    """VAN has two Elias Petterssons (a centre and a defenceman)."""
    vancouver = parse_roster(nhl_fixture("roster_VAN"), "VAN")
    assert match_player("Elias Pettersson", vancouver) is None
    found = match_player("Jonathan Lekkerimaki", vancouver)  # Lekkerimäki
    assert found is not None and found.nhl_id == 8483476
    goalie = match_player("Leevi Merilainen", vancouver)
    assert goalie is not None and is_goalie(goalie)
    assert not is_goalie(found)
