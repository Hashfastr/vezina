import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from vezina.games import topic
from vezina.nhl.models import GameClock, PlayByPlay

T = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


def at(pbp, time_remaining, state="LIVE", **kw):
    clock = GameClock(2, "REG", time_remaining, True, kw.get("in_intermission", False))
    return dataclasses.replace(pbp, state=state, clock=clock)


def test_rough_minutes():
    assert [topic.rough_minutes(s) for s in (0, 1, 300, 301, 754, 900)] == [0, 5, 5, 10, 15, 15]


def test_clock_text_rounds_only_time_left(pbp):
    assert topic.clock_text(at(pbp, "12:34")) == "🏒 2nd · ~15 min left"
    assert topic.clock_text(at(pbp, "04:59")) == "🏒 2nd · ~5 min left"
    assert topic.clock_text(at(pbp, "00:00")) == "⏱️ End of 2nd"
    assert topic.clock_text(at(pbp, "05:00", in_intermission=True)) == "⏱️ Intermission"
    assert topic.clock_text(at(pbp, "05:00", state="OFF")) == "🏁 Final"


def test_intermission_text():
    ends = T + timedelta(minutes=15)
    assert topic.intermission_text(1, ends, T) == "⏱️ 1st intermission · ~15 min left"
    assert topic.intermission_text(2, ends, T + timedelta(minutes=11)) == (
        "⏱️ 2nd intermission · ~5 min left"
    )
    assert topic.intermission_text(1, ends, ends) is None


def test_topic_and_should_update():
    assert topic.topic("EDM", "CAR", None) == "EDM at CAR"
    assert topic.topic("EDM", "CAR", "🏁 Final") == "EDM at CAR · 🏁 Final"
    assert topic.should_update("a", None, None, T)
    assert not topic.should_update("a", "a", T, T + timedelta(hours=1))
    assert not topic.should_update("b", "a", T, T + timedelta(minutes=4, seconds=59))
    assert topic.should_update("b", "a", T, T + timedelta(minutes=5))
