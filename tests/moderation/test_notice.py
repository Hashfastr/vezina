from vezina.moderation.actions import QUARANTINE_MINUTES
from vezina.moderation.notice import (
    FEEDBACK_HINT,
    QUOTED_LINK_HINT,
    action_notice,
    link_quarantine_notice,
)


def test_notice_names_what_happened_and_feedback():
    text = action_notice("Freaks", "#general", ["phishing_domain", "phishing_domain"], 60, 1)
    assert text is not None
    assert "removed your message and muted you for 60 min in #general" in text
    assert "a known scam link" in text and text.count("scam") == 1
    assert FEEDBACK_HINT in text and "/feedback" in text
    assert QUOTED_LINK_HINT in text  # a link mute short of quarantine: quoted or reposted


def test_notice_never_quotes_the_matched_word_and_handles_unknown_detectors():
    text = action_notice("S", "#c", ["severe_word", "mystery"], 0, 3)
    assert text is not None and "removed 3 messages" in text and "muted" not in text
    assert action_notice("S", "#c", ["mystery"], 10, 0).count("a rule break") == 1  # type: ignore[union-attr]


def test_nothing_done_no_notice():
    assert action_notice("S", "#c", ["spam_rate"], 0, 0) is None


def test_link_quarantine_notice_is_friendly_and_never_shows_the_link():
    for detector in ("phishing_domain", "dangerous_link", "malicious_link", "discord_lookalike"):
        text = action_notice("Freaks", "#general", [detector], QUARANTINE_MINUTES, 2)
        assert text == link_quarantine_notice("Freaks", "#general")
    text = link_quarantine_notice("Freaks", "#general")
    assert "flagged as unsafe" in text and "paused your chatting" in text
    assert "not a punishment" in text and "compromised" in text and "2FA" in text
    assert "/feedback" in text and "http" not in text
    # other quarantines keep the plain notice
    hop = action_notice("Freaks", "#general", ["channel_hop"], QUARANTINE_MINUTES, 3)
    assert hop is not None and "until a moderator reviews it" in hop


def test_quoted_link_hint_only_for_link_mutes():
    text = action_notice("S", "#c", ["malicious_link"], 60, 1)
    assert text is not None and "without the link itself" in text and "http" not in text
    assert QUOTED_LINK_HINT not in (action_notice("S", "#c", ["severe_word"], 60, 1) or "")


def test_fake_discord_link_mute_says_why():
    text = action_notice("Freaks", "#general", ["discord_lookalike"], 60, 1)
    assert text is not None and "a fake Discord link (a common scam)" in text
    assert QUOTED_LINK_HINT in text


def test_too_many_links_warning_says_why():
    from vezina.moderation.notice import warning_notice

    text = warning_notice("Srv", "#general", ["too_many_links"])
    assert "more links than can be checked" in text


def test_link_flood_warning_names_the_per_message_cap():
    from vezina.moderation.notice import warning_notice
    from vezina.moderation.virustotal import MESSAGE_LINKS_MAX

    text = warning_notice("Srv", "#general", ["link_flood"])
    assert f"more new links than can be checked at once (over {MESSAGE_LINKS_MAX})" in text
