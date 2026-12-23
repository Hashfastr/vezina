import pytest

from vezina.names import game_channel, is_game_channel, team_category, team_channel
from vezina.nhl.teams import team


def test_team_names():
    tor = team("TOR")
    assert team_category(tor) == "Toronto Maple Leafs"
    assert team_channel(tor, "general") == "maple-leafs-general"
    with pytest.raises(ValueError):
        team_channel(tor, "nope")


def test_game_channel_home_second():
    assert game_channel("EDM", "CAR") == "edm-at-car"


def test_is_game_channel_matches_game_channel_names_only():
    assert is_game_channel(game_channel("EDM", "CAR"))
    assert not is_game_channel("edm-at-car-old")
    assert not is_game_channel("maple-leafs-general")
    assert not is_game_channel("")
