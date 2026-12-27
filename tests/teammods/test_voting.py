from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from vezina.config import Config, TeamModsConfig
from vezina.nhl.teams import team
from vezina.teammods.voting import (
    Outcome,
    Standing,
    appoint_error,
    failure_reason,
    nomination_error,
    nominee_error,
    poll_closes_at,
    standing,
    standing_error,
    tally,
    vote_counts,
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


def test_tally_duplicates_collapse():
    assert tally([1, 1, 2], [3, 3], 1) == Outcome(passed=True, yes=2, no=1)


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


NOW = datetime(2026, 3, 1, tzinfo=UTC)
CFG = TeamModsConfig()  # 7 days of account, 3 in the server, no minors
ESTABLISHED = Standing(
    onboarded=True,
    is_minor=False,
    account_days=30,
    member_days=30,
    team="TOR",
    team_since=NOW - timedelta(days=10),
)


def test_standing_from_the_account_and_profile_row():
    member = SimpleNamespace(created_at=NOW - timedelta(days=30), joined_at=NOW - timedelta(days=2))
    since = (NOW - timedelta(days=1)).isoformat()
    row = {"onboarded_at": "t", "is_minor": 1, "team": "TOR", "team_since": since}
    assert standing(member, row, NOW) == Standing(
        onboarded=True,
        is_minor=True,
        account_days=30,
        member_days=2,
        team="TOR",
        team_since=NOW - timedelta(days=1),
    )
    no_profile = SimpleNamespace(created_at=NOW - timedelta(days=1))  # a User: no joined_at
    assert standing(no_profile, None, NOW) == Standing(False, False, 1, 0.0, None, None)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({}, None),
        ({"onboarded": False}, "You must finish onboarding first."),
        ({"account_days": 6}, "You need a Discord account at least 7 days old."),
        ({"member_days": 2}, "You must have been in the server at least 3 days."),
    ],
)
def test_standing_error(change, error):
    assert standing_error(replace(ESTABLISHED, **change), CFG, "You") == error


def test_nominee_error_keeps_minors_out_unless_allowed():
    assert nominee_error(ESTABLISHED, CFG) is None
    assert nominee_error(replace(ESTABLISHED, member_days=0), CFG) == (
        "They must have been in the server at least 3 days."
    )
    minor = replace(ESTABLISHED, is_minor=True)
    assert nominee_error(minor, CFG) == "They can't be a team moderator."
    assert nominee_error(minor, replace(CFG, minors_can_moderate=True)) is None


def test_vote_counts_from_established_fans_of_the_team_before_the_poll():
    opened = NOW - timedelta(days=1)
    assert vote_counts(ESTABLISHED, "TOR", CFG, opened)
    assert not vote_counts(ESTABLISHED, "EDM", CFG, opened)  # another team's fan
    assert not vote_counts(replace(ESTABLISHED, account_days=1), "TOR", CFG, opened)
    hopped = replace(ESTABLISHED, team_since=NOW)  # picked the team after the poll opened
    assert not vote_counts(hopped, "TOR", CFG, opened)
    assert vote_counts(replace(ESTABLISHED, team_since=None), "TOR", CFG, opened)
    assert vote_counts(hopped, "TOR", CFG, None)


def test_appoint_error_skips_the_age_guards():
    config = Config()
    fresh = replace(ESTABLISHED, account_days=0, member_days=0)
    assert appoint_error("m", TOR, fresh, config) is None  # anti-alt guards: votes only
    assert appoint_error(SimpleNamespace(bot=True), TOR, fresh, config) == (
        "Bots can't be team moderators."
    )
    assert appoint_error("m", None, fresh, config) == "m has no team role; pick the team."
    unfinished = replace(fresh, onboarded=False)
    assert appoint_error("m", TOR, unfinished, config) == "m must finish onboarding first."
    minor = replace(fresh, is_minor=True)
    assert appoint_error("m", TOR, minor, config) == "They can't be a team moderator."
    allowed = replace(config, teammods=replace(config.teammods, minors_can_moderate=True))
    assert appoint_error("m", TOR, minor, allowed) is None
