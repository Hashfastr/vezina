import pytest

from vezina.nhl.teams import team
from vezina.teammods.voting import Outcome, nomination_error, tally

TOR = team("TOR")


@pytest.mark.parametrize(
    ("yes", "no", "turnout", "passed"),
    [
        ({1, 2, 3}, {4}, 4, True),
        ({1, 2, 3}, {4}, 5, False),  # turnout not met
        ({1, 2}, {3, 4}, 1, False),  # tie fails
        (set(), set(), 0, False),  # 0 > 0 is false
        ({1}, set(), 1, True),
    ],
)
def test_tally(yes, no, turnout, passed):
    assert tally(yes, no, turnout).passed is passed


def test_tally_double_voters_cancel_and_duplicates_collapse():
    assert tally([1, 1, 2, 3], [3], 1) == Outcome(passed=True, yes=2, no=0)


def check(team_=TOR, **overrides):
    args = dict(
        nominator_id=1,
        nominee_id=2,
        nominee_is_bot=False,
        nominee_on_team=True,
        nominee_is_mod=False,
        nominee_has_open=False,
    )
    return nomination_error(team_, **{**args, **overrides})


def test_nomination_ok():
    assert check() is None


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"team_": None}, "team role"),
        ({"nominee_is_bot": True}, "Bots"),
        ({"nominee_id": 1}, "yourself"),
        ({"nominee_on_team": False}, "Toronto Maple Leafs fan"),
        ({"nominee_is_mod": True}, "already"),
        ({"nominee_has_open": True}, "open nomination"),
    ],
)
def test_nomination_errors(overrides, fragment):
    assert fragment in check(**overrides)
