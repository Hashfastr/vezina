import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from vezina.games import vc_status
from vezina.nhl.models import GameClock, PlayByPlay

T = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


def at(pbp, state="LIVE", **clock):
    base = {
        "period": 2,
        "period_type": "REG",
        "time_remaining": "12:34",
        "running": True,
        "in_intermission": False,
    }
    return dataclasses.replace(pbp, state=state, clock=GameClock(**{**base, **clock}))


def test_minutes_left():
    assert vc_status.minutes_left("12:34") == 13
    assert vc_status.minutes_left("12:00") == 12
    assert vc_status.minutes_left("00:01") == 1
    assert vc_status.minutes_left("00:00") == 0
    assert vc_status.minutes_left("") is None


def test_clock_status(pbp):
    assert vc_status.clock_status(at(pbp)) == "🏒 2nd · 13 min left"
    assert vc_status.clock_status(at(pbp, period=4, period_type="OT", time_remaining="04:10")) == (
        "🏒 OT · 5 min left"
    )
    assert vc_status.clock_status(at(pbp, time_remaining="00:00")) == "⏱️ End of 2nd"
    # NHL-clock fallback when no countdown runs: never a bare "Intermission"
    assert vc_status.clock_status(at(pbp, in_intermission=True)) == (
        "⏱️ 2nd intermission · 13 min left"
    )
    assert vc_status.clock_status(
        at(pbp, period=1, in_intermission=True, time_remaining="00:00")
    ) == ("⏱️ 1st intermission")
    assert vc_status.clock_status(
        at(pbp, period=4, period_type="OT", in_intermission=True, time_remaining="01:30")
    ) == ("⏱️ OT intermission · 2 min left")
    assert vc_status.clock_status(at(pbp, period=5, period_type="SO")) == "🏒 Shootout"
    assert vc_status.clock_status(at(pbp, time_remaining="?")) == "🏒 2nd"
    assert vc_status.clock_status(at(pbp, state="OFF")) == vc_status.FINAL
    assert vc_status.clock_status(dataclasses.replace(pbp, state="PRE", clock=None)) is None


def test_should_update():
    a, b = "🏒 2nd · 13 min left", "🏒 2nd · 12 min left"
    assert vc_status.should_update(a, None, None, T)
    assert not vc_status.should_update(a, a, T, T + timedelta(minutes=5))
    assert not vc_status.should_update(b, a, T, T + timedelta(seconds=30))
    assert vc_status.should_update(b, a, T, T + timedelta(seconds=60))
    assert vc_status.should_update(vc_status.FINAL, a, T, T + timedelta(seconds=1))
    assert not vc_status.should_update(None, a, T, T + timedelta(minutes=5))
