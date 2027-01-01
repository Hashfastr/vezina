from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from vezina.config import GamesConfig
from vezina.games.lifecycle import (
    Archive,
    MarkFinal,
    MarkLive,
    OpenChannels,
    merge_schedules,
    next_action,
    previous_schedule_day,
)
from vezina.nhl.models import ScheduledGame

CFG = GamesConfig()  # open 30 min before, archive 30 min after
START = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


@pytest.mark.parametrize(
    ("row", "api", "final_at", "now", "expected"),
    [
        # scheduled: opens at T-30, not before
        ("scheduled", "FUT", None, at(-31), None),
        ("scheduled", "FUT", None, at(-30), OpenChannels()),
        ("scheduled", "PRE", None, at(-10), OpenChannels()),
        # offline recovery: already live when first seen
        ("scheduled", "LIVE", None, at(40), OpenChannels()),
        ("scheduled", "CRIT", None, at(170), OpenChannels()),
        # already final when first seen: archived quietly, never opened
        ("scheduled", "OFF", at(150), at(170), Archive()),  # missed: no channels
        ("scheduled", "FINAL", at(150), at(180), Archive()),
        ("scheduled", "OFF", None, at(170), Archive()),
        # open -> live / final
        ("open", "PRE", None, at(-5), None),
        ("open", "LIVE", None, at(1), MarkLive()),
        ("open", "OFF", None, at(150), MarkFinal()),
        # live -> final
        ("live", "LIVE", None, at(60), None),
        ("live", "FINAL", None, at(150), MarkFinal()),
        ("live", "OFF", None, at(150), MarkFinal()),
        # final -> archived after 30 min
        ("final", "OFF", at(150), at(179), None),
        ("final", "OFF", at(150), at(180), Archive()),
        ("final", None, at(150), at(200), Archive()),
        ("final", "OFF", None, at(150), Archive()),
        # archived is terminal
        ("archived", "LIVE", None, at(10), None),
        # unknown API state: nothing but the final timer
        ("scheduled", None, None, at(0), None),
        ("live", None, None, at(60), None),
    ],
)
def test_next_action(row, api, final_at, now, expected):
    assert next_action(row, api, START, final_at, now, CFG) == expected


def test_postponed_games_never_open_and_open_ones_are_archived():
    assert next_action("scheduled", "FUT", START, None, at(0), CFG, postponed=True) is None
    assert next_action("open", "FUT", START, None, at(0), CFG, postponed=True) == Archive()
    assert next_action("archived", "FUT", START, None, at(0), CFG, postponed=True) is None


def test_respects_config():
    cfg = GamesConfig(open_before_minutes=60, archive_after_minutes=5)
    assert next_action("scheduled", "FUT", START, None, at(-60), cfg) == OpenChannels()
    assert next_action("final", "OFF", START, at(150), at(155), cfg) == Archive()


def test_unknown_state_raises():
    with pytest.raises(ValueError):
        next_action("bogus", "FUT", START, None, at(0), CFG)


# ---- yesterday's schedule (late games past midnight Eastern) --------------------


def stored(state="scheduled", start=START, game_id=1):
    return SimpleNamespace(game_id=game_id, state=state, start_utc=start)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # EST (UTC-5): 05:59 ET is early, 06:00 is not
        (datetime(2026, 11, 22, 10, 59, tzinfo=UTC), date(2026, 11, 21)),
        (datetime(2026, 11, 22, 11, 0, tzinfo=UTC), None),
        # EDT (UTC-4): the same UTC times are an hour later in Eastern
        (datetime(2026, 7, 2, 9, 59, tzinfo=UTC), date(2026, 7, 1)),
        (datetime(2026, 7, 2, 10, 0, tzinfo=UTC), None),
        # the night DST ends (Sun Nov 1 2026, 02:00 EDT -> 01:00 EST)
        (datetime(2026, 11, 1, 4, 30, tzinfo=UTC), date(2026, 10, 31)),  # 00:30 EDT
        (datetime(2026, 11, 1, 10, 30, tzinfo=UTC), date(2026, 10, 31)),  # 05:30 EST
        (datetime(2026, 11, 1, 11, 0, tzinfo=UTC), None),  # 06:00 EST
        # before midnight Eastern it is still "today" even though UTC has rolled over
        (datetime(2026, 11, 22, 3, 0, tzinfo=UTC), None),  # 22:00 ET
    ],
)
def test_previous_schedule_day_in_the_early_eastern_hours(now, expected):
    assert previous_schedule_day(now, [], set()) == expected


NOON_SUN = datetime(2026, 11, 22, 17, 0, tzinfo=UTC)  # 12:00 ET Sun Nov 22
LATE_SAT = datetime(2026, 11, 22, 3, 0, tzinfo=UTC)  # 22:00 ET Sat Nov 21


@pytest.mark.parametrize(
    ("game", "listed", "expected"),
    [
        (stored("scheduled", LATE_SAT), set(), date(2026, 11, 21)),
        (stored("live", LATE_SAT), set(), date(2026, 11, 21)),
        (stored("open", LATE_SAT), set(), date(2026, 11, 21)),
        (stored("scheduled", LATE_SAT), {1}, None),  # today's schedule still lists it
        (stored("final", LATE_SAT), set(), None),  # only the archive timer is left
        (stored("archived", LATE_SAT), set(), None),
        # started before yesterday's Eastern midnight (23:59 ET Fri)
        (stored("scheduled", datetime(2026, 11, 21, 4, 59, tzinfo=UTC)), set(), None),
        (stored("scheduled", datetime(2026, 11, 21, 5, 0, tzinfo=UTC)), set(), date(2026, 11, 21)),
        # not started yet: e.g. a game beyond the schedule's week
        (stored("scheduled", NOON_SUN + timedelta(days=8)), set(), None),
    ],
)
def test_previous_schedule_day_for_stored_games_today_does_not_list(game, listed, expected):
    assert previous_schedule_day(NOON_SUN, [game], listed) == expected


def test_merge_schedules_dedupes_and_the_later_schedule_wins():
    old = ScheduledGame(1, "EDM", "CAR", START, "FUT")
    new = ScheduledGame(1, "EDM", "CAR", START, "LIVE")
    other = ScheduledGame(2, "TOR", "MTL", START, "FUT")
    merged = merge_schedules([old, other], [new])
    assert merged == {1: new, 2: other}
    assert merge_schedules([], []) == {}


def test_a_pending_summary_holds_the_archive_up_to_its_max_wait():
    cfg = GamesConfig(archive_after_minutes=30, summary_max_wait_minutes=180)
    final = at(150)
    # posted (or no webhook to post with): archived after 30 min as before
    assert next_action("final", "OFF", START, final, at(180), cfg) == Archive()
    # pending: held past the 30 min, until the summary's max wait
    assert next_action("final", "OFF", START, final, at(180), cfg, summary_pending=True) is None
    assert next_action("final", "OFF", START, final, at(329), cfg, summary_pending=True) is None
    assert (
        next_action("final", "OFF", START, final, at(330), cfg, summary_pending=True) == Archive()
    )
    # never before the usual 30 min, even with a shorter max wait
    short = GamesConfig(archive_after_minutes=30, summary_max_wait_minutes=10)
    assert next_action("final", "OFF", START, final, at(170), short, summary_pending=True) is None
