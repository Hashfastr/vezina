from datetime import UTC, datetime

import pytest

from vezina.nhl.teams import team
from vezina.teammods.voting import (
    Outcome,
    failure_reason,
    nomination_error,
    poll_closes_at,
    tally,
)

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


ET = "America/New_York"


@pytest.mark.parametrize(
    ("opened", "closes"),
    [
        # Mon 10:00 ET -> midnight ending Tue (05:00 UTC Wed, EST)
        (datetime(2026, 11, 23, 15, 0, tzinfo=UTC), datetime(2026, 11, 25, 5, 0, tzinfo=UTC)),
        # Mon 23:59 ET (already Tue in UTC) still closes when Tue ends in ET
        (datetime(2026, 11, 24, 4, 59, tzinfo=UTC), datetime(2026, 11, 25, 5, 0, tzinfo=UTC)),
        # Tue 00:00 ET -> closes when Wed ends: a full 48 hours
        (datetime(2026, 11, 24, 5, 0, tzinfo=UTC), datetime(2026, 11, 26, 5, 0, tzinfo=UTC)),
        # across the DST change (Sun 2026-11-01): EDT open, EST close
        (datetime(2026, 10, 31, 16, 0, tzinfo=UTC), datetime(2026, 11, 2, 5, 0, tzinfo=UTC)),
    ],
)
def test_poll_closes_at_midnight_et_ending_next_day(opened, closes):
    assert poll_closes_at(opened, ET) == closes


def test_failure_reason():
    low = Outcome(passed=False, yes=1, no=0)
    assert failure_reason(low, 5, 1, True) == "1 eligible vote(s), at least 5 needed."
    tie = Outcome(passed=False, yes=3, no=3)
    assert failure_reason(tie, 5, 6, True) == "approvals must outnumber rejections."
    none = Outcome(passed=False, yes=0, no=0)
    text = failure_reason(none, 5, 2, True)
    assert text.startswith("0 eligible vote(s), at least 5 needed; approvals must")
    assert "2 vote(s) not counted" in text
    assert "no longer a fan" in failure_reason(Outcome(True, 5, 0), 5, 5, False)
