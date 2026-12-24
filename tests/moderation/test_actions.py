from datetime import UTC, datetime, timedelta

from vezina.moderation.actions import (
    NO_ACTION,
    IncidentThrottle,
    MessageIndex,
    Response,
    keeps_longer_timeout,
    plan_response,
)
from vezina.moderation.detectors import Severity, Verdict

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
HIGH = Severity.HIGH
LOW = Severity.LOW


def v(severity, detector="d", ids=(1,), reason="r"):
    return Verdict(severity, reason, detector, tuple(ids))


def test_plan_no_verdicts():
    assert plan_response([]) == NO_ACTION
    assert not NO_ACTION.should_report


def test_plan_low_only_reports_quietly():
    r = plan_response([v(LOW, "report_word"), v(LOW, "spam_rate")], timeout_minutes=30)
    assert r.severity is LOW
    assert r.should_report
    assert not r.should_timeout and not r.ping_moderators
    assert r.delete_ids == () and r.timeout_minutes == 0
    assert r.detectors == ("report_word", "spam_rate")


def test_plan_high_times_out_deletes_union_and_pings():
    verdicts = [
        v(HIGH, "burst", ids=(3, 1), reason="burst"),
        v(HIGH, "severe", ids=(1, 5), reason="slur"),
        v(LOW, "report", ids=(9,), reason="low"),
    ]
    r = plan_response(verdicts, timeout_minutes=45)
    assert r.severity is HIGH
    assert r.should_timeout and r.ping_moderators and r.should_report
    assert r.timeout_minutes == 45
    assert r.delete_ids == (1, 3, 5)  # LOW message ids are not deleted
    assert r.reasons == ("burst", "slur", "low")


def high():
    return plan_response([v(HIGH, "severe", ids=(1,))])


def low(detector="report_word"):
    return plan_response([v(LOW, detector)])


def test_throttle_first_high_passes_then_repeats_only_delete():
    t = IncidentThrottle(high_seconds=60)
    assert t.admit(1, high(), T0) == high()
    repeat = t.admit(1, plan_response([v(HIGH, "burst", ids=(7, 8))]), T0 + timedelta(seconds=5))
    assert repeat.delete_ids == (7, 8)
    assert not (repeat.should_timeout or repeat.should_report or repeat.ping_moderators)
    # Another user is unaffected; the window expires.
    assert t.admit(2, high(), T0).should_report
    assert t.admit(1, high(), T0 + timedelta(seconds=61)).should_timeout


def test_throttle_low_suppressed_during_high_incident():
    t = IncidentThrottle(high_seconds=60)
    t.admit(1, high(), T0)
    assert not t.admit(1, low(), T0 + timedelta(seconds=1)).should_report


def test_throttle_low_once_per_user_and_detector():
    t = IncidentThrottle(low_seconds=600)
    assert t.admit(1, low(), T0).should_report
    assert not t.admit(1, low(), T0 + timedelta(minutes=5)).should_report
    assert t.admit(1, low("spam_rate"), T0 + timedelta(minutes=5)).should_report
    assert t.admit(2, low(), T0).should_report
    assert t.admit(1, low(), T0 + timedelta(minutes=10)).should_report


def test_throttle_suppressed_low_does_not_extend_window():
    t = IncidentThrottle(low_seconds=600)
    t.admit(1, low(), T0)
    t.admit(1, low(), T0 + timedelta(minutes=9))
    assert t.admit(1, low(), T0 + timedelta(minutes=10)).should_report


def test_throttle_low_does_not_block_high():
    t = IncidentThrottle()
    t.admit(1, low(), T0)
    assert t.admit(1, high(), T0).should_timeout


def test_throttle_clear_and_prune():
    t = IncidentThrottle(high_seconds=60, low_seconds=60)
    t.admit(1, high(), T0)
    t.clear(1)
    assert t.admit(1, high(), T0).should_timeout
    t.admit(2, low(), T0)
    t.prune(T0 + timedelta(seconds=61))
    assert t._high_until == {} and t._low_until == {}


def test_throttle_passes_no_action_through():
    assert IncidentThrottle().admit(1, NO_ACTION, T0) == NO_ACTION
    assert isinstance(NO_ACTION, Response)


def test_message_index_bounded_lru():
    index = MessageIndex(max_size=3)
    for i in range(1, 5):
        index.add(i, i * 10)
    assert len(index) == 3
    assert index.channel_of(1) is None
    assert index.channel_of(4) == 40
    index.add(2, 20)  # refresh 2 so 3 is evicted next
    index.add(5, 50)
    assert index.channel_of(3) is None
    assert index.channel_of(2) == 20


def test_keeps_longer_timeout():
    hour = timedelta(hours=1)
    assert keeps_longer_timeout(T0 + timedelta(days=28), hour, T0)  # a quarantine's
    assert not keeps_longer_timeout(T0 + timedelta(minutes=30), hour, T0)
    assert not keeps_longer_timeout(T0 - timedelta(days=1), hour, T0)  # ran out
    assert not keeps_longer_timeout(None, hour, T0)
