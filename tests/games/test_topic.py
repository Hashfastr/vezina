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


def test_minutes_left():
    assert topic.minutes_left("12:34") == 13
    assert topic.minutes_left("12:00") == 12
    assert topic.minutes_left("00:01") == 1
    assert topic.minutes_left("00:00") == 0
    assert topic.minutes_left("") is None


def test_clock_text_is_period_only(pbp):
    assert topic.clock_text(at(pbp, "12:34")) == "🏒 2nd period"
    ot = dataclasses.replace(pbp, state="LIVE", clock=GameClock(4, "OT", "04:10", True, False))
    assert topic.clock_text(ot) == "🏒 OT"
    # the end of the period reads as the intermission that follows: one topic edit
    assert topic.clock_text(at(pbp, "00:00")) == "⏱️ 2nd intermission"
    # the NHL's intermission reads the same: no extra edit
    assert topic.clock_text(at(pbp, "05:00", in_intermission=True)) == "⏱️ 2nd intermission"
    ot_break = dataclasses.replace(
        pbp, state="LIVE", clock=GameClock(4, "OT", "10:00", False, True)
    )
    assert topic.clock_text(ot_break) == "⏱️ OT intermission"  # playoffs, before 2OT
    assert topic.clock_text(at(pbp, "05:00", state="OFF")) == topic.FINAL == "🏁 Final"


def test_clock_text_shootout_overtime_end_and_odd_clocks(pbp):
    def live(clock):
        return dataclasses.replace(pbp, state="LIVE", clock=clock)

    assert topic.clock_text(live(GameClock(5, "SO", "00:00", False, False))) == "🏒 Shootout"
    assert topic.clock_text(at(pbp, "--")) == "🏒 2nd"  # unparseable: no time to round
    ot_end = live(GameClock(4, "OT", "00:00", False, False))
    assert topic.clock_text(ot_end) == "⏱️ End of OT"  # no intermission after OT
    assert topic.clock_text(dataclasses.replace(pbp, state="FUT", clock=None)) is None


def test_topic_and_should_update():
    assert topic.topic("EDM", "CAR", None) == "EDM at CAR"
    assert topic.topic("EDM", "CAR", "🏁 Final") == "EDM at CAR · 🏁 Final"
    assert topic.should_update("a", None, None, T)
    assert not topic.should_update("a", "a", T, T + timedelta(hours=1))
    assert not topic.should_update("b", "a", T, T + timedelta(minutes=4, seconds=59))
    assert topic.should_update("b", "a", T, T + timedelta(minutes=5))
