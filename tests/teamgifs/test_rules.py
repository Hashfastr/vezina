import pytest

from vezina.games.events import EVENT_KEYS
from vezina.teamgifs import rules


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/fun.gif",
        "https://example.com/a/b/clip.GIFV",
        "https://cdn.example.org/goal.mp4",
        "https://example.com/x.webp",
        "https://tenor.com/view/hockey-goal-123",
        "https://www.tenor.com/view/hockey-goal-123",
        "https://media.tenor.com/abc/goal.gif",
        "https://giphy.com/gifs/hockey-abc",
        "https://media.giphy.com/media/abc/giphy",
        "https://i.imgur.com/abc",
    ],
)
def test_valid_urls(url):
    assert rules.validate_gif_url(url) is None


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("http://example.com/fun.gif", rules.NOT_HTTPS),
        ("ftp://example.com/fun.gif", rules.NOT_HTTPS),
        ("example.com/fun.gif", rules.NOT_HTTPS),
        ("javascript:alert(1)", rules.NOT_HTTPS),
        ("https:///fun.gif", rules.INVALID),
        ("", rules.INVALID),
        ("https://example.com/fun gif.gif", rules.INVALID),
        ("https://example.com/" + "a" * 500 + ".gif", rules.INVALID),
        ("https://[::1/fun.gif", rules.INVALID),
        ("https://example.com/page.html", rules.NOT_MEDIA),
        ("https://imgur.com/abc", rules.NOT_MEDIA),
        ("https://evil-tenor.com/view/x", rules.NOT_MEDIA),
        ("https://tenor.com.evil.net/view/x", rules.NOT_MEDIA),
    ],
)
def test_invalid_urls(url, error):
    assert rules.validate_gif_url(url) == error


def test_query_string_does_not_count_as_extension():
    assert rules.validate_gif_url("https://example.com/page?file=x.gif") == rules.NOT_MEDIA
    assert rules.validate_gif_url("https://example.com/x.gif?size=2") is None


def test_decision_for():
    assert rules.decision_for("✅") == rules.APPROVED
    assert rules.decision_for("❌") == rules.DENIED
    assert rules.decision_for("👍") is None


def test_every_event_has_a_label():
    assert all(rules.event_label(k) != k for k in EVENT_KEYS)
    assert rules.event_label("other") == "other"


def test_klipy_links_accepted():
    assert rules.validate_gif_url("https://klipy.com/gifs/colorado-avalanche-avalanche-55") is None
    assert rules.validate_gif_url("https://static.klipy.com/ii/abc/x.mp4") is None
    assert rules.validate_gif_url("https://klipy.com.evil.net/gifs/x") == rules.NOT_MEDIA


def test_is_gif_page():
    assert rules.is_gif_page("https://klipy.com/gifs/colorado-avalanche-avalanche-55")
    assert rules.is_gif_page("https://www.tenor.com/view/goal-123")
    assert rules.is_gif_page("https://giphy.com/gifs/hockey-abc")
    assert not rules.is_gif_page("https://media.tenor.com/abc/goal.gif")
    assert not rules.is_gif_page("https://klipy.com/x/goal.mp4")
    assert not rules.is_gif_page("https://i.imgur.com/abc.gif")
