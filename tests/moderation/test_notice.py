from vezina.moderation.notice import FEEDBACK_HINT, action_notice


def test_notice_names_what_happened_and_feedback():
    text = action_notice("Freaks", "#general", ["phishing_domain", "phishing_domain"], 60, 1)
    assert text is not None
    assert "removed your message and muted you for 60 min in #general" in text
    assert "a known scam link" in text and text.count("scam") == 1
    assert FEEDBACK_HINT in text and "/feedback" in text


def test_notice_never_quotes_the_matched_word_and_handles_unknown_detectors():
    text = action_notice("S", "#c", ["severe_word", "mystery"], 0, 3)
    assert text is not None and "removed 3 messages" in text and "muted" not in text
    assert action_notice("S", "#c", ["mystery"], 10, 0).count("a rule break") == 1  # type: ignore[union-attr]


def test_nothing_done_no_notice():
    assert action_notice("S", "#c", ["spam_rate"], 0, 0) is None
