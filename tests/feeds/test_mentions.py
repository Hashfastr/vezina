"""vezina-30e: which teams a #news-feed post mentions (vezina.feeds.mentions)."""

from vezina.feeds.mentions import mentioned_teams


def abbrevs(teams) -> list[str]:
    return [t.abbrev for t in teams]


def test_team_role_mentions_in_order_each_team_once():
    found = mentioned_teams(
        ["Toronto Maple Leafs", "Moderator", "Boston Bruins", "Toronto Maple Leafs"]
    )
    assert abbrevs(found) == ["TOR", "BOS"]


def test_only_roles_named_for_a_team_count():
    assert mentioned_teams(["Leafs", "News", "Swear Jar", "Maple Leafs"]) == []
    assert abbrevs(mentioned_teams(["Seattle Kraken"])) == ["SEA"]


def test_no_role_mentions_no_team():
    assert mentioned_teams([]) == []
