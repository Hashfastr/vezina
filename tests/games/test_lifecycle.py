from datetime import UTC, datetime, timedelta

import pytest

from vezina.config import GamesConfig
from vezina.games.lifecycle import Archive, MarkFinal, MarkLive, OpenChannels, next_action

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
        # already final: open only if it finished recently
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
