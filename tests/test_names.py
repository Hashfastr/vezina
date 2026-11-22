import pytest

from vezina.names import game_channel, team_category, team_channel
from vezina.nhl.teams import team


def test_team_names():
    tor = team("TOR")
    assert team_category(tor) == "Toronto Maple Leafs"
    assert team_channel(tor, "general") == "maple-leafs-general"
    with pytest.raises(ValueError):
        team_channel(tor, "nope")


def test_game_channel_home_second():
    assert game_channel("EDM", "CAR") == "edm-at-car"
