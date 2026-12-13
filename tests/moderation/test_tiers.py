from datetime import UTC, datetime, timedelta

from vezina.moderation.actions import QUARANTINE_MINUTES, IncidentThrottle, plan_response
from vezina.moderation.detectors import Severity, Verdict
from vezina.moderation.notice import FEEDBACK_HINT, WARNINGS, action_notice, warning_notice
from vezina.moderation.reports import _action_text

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def v(sev, det, ids=(1,)):
    return Verdict(sev, "r", det, tuple(ids))


def test_warn_deletes_and_warns_without_mute_or_ping():
    r = plan_response([v(Severity.WARN, "pg13_word"), v(Severity.LOW, "new_account_link", (2,))])
    assert r.severity is Severity.WARN and r.delete_ids == (1,)
    assert r.warn and r.should_report and not r.should_timeout and not r.ping_moderators
    assert "Member warned" in _action_text(r)


def test_security_quarantines_and_pings():
    r = plan_response([v(Severity.SECURITY, "channel_hop", (1, 2, 3)), v(Severity.WARN, "x")])
    assert r.quarantine and r.should_timeout and r.ping_moderators and not r.warn
    assert r.timeout_minutes == QUARANTINE_MINUTES and r.delete_ids == (1, 2, 3)
    assert "Quarantined" in _action_text(r)


def test_security_escalates_a_high_incident_once():
    t = IncidentThrottle()
    assert t.admit(1, plan_response([v(Severity.HIGH, "spam_rate")]), T0).should_timeout
    sec = t.admit(1, plan_response([v(Severity.SECURITY, "channel_hop")]), T0)
    assert sec.quarantine
    again = t.admit(1, plan_response([v(Severity.SECURITY, "channel_hop", (5,))]), T0)
    assert not again.quarantine and again.delete_ids == (5,)


def test_warn_repeats_still_delete_but_warn_once():
    t = IncidentThrottle()
    first = t.admit(1, plan_response([v(Severity.WARN, "vertical_spam")]), T0)
    second = t.admit(1, plan_response([v(Severity.WARN, "vertical_spam", (2,))]), T0)
    assert first.warn and not second.warn and second.delete_ids == (2,)
    later = T0 + timedelta(hours=1)
    assert t.admit(1, plan_response([v(Severity.WARN, "vertical_spam")]), later).warn


def test_warning_texts_point_to_feedback():
    piracy = warning_notice("Freaks", "#general", ["piracy_link"])
    assert WARNINGS["piracy_link"] in piracy and FEEDBACK_HINT in piracy
    words = warning_notice("Freaks", "#general", ["pg13_word"])
    assert "PG-13" in words and "/feedback" in words
    assert "it broke a rule" in warning_notice("S", "#c", ["mystery"])


def test_quarantine_notice_says_until_reviewed():
    text = action_notice("S", "#c", ["channel_hop"], QUARANTINE_MINUTES, 3)
    assert text is not None and "until a moderator reviews it" in text
