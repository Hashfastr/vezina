import pytest

from vezina.games.events import GIF_EVENT_KEYS
from vezina.teamgifs import rules


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/fun.gif",
        "https://cdn.example.org/goal.mp4",
        "https://media.tenor.com/abc/goal.gif",
        "https://media.giphy.com/media/abc/giphy",
        "https://static.klipy.com/ii/abc/x.mp4",
        "https://i.imgur.com/abc",
        "https://cdn.discordapp.com/attachments/1/2/goal.gif",
        "https://example.com/page.html",  # whether it's a file is decided by its bytes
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
        ("https://example.com:99999/fun.gif", rules.INVALID),  # port out of range
        ("https://example..com/fun.gif", rules.INVALID),  # empty label: can't resolve
        ("https://klipy.com/gifs/colorado-avalanche-avalanche-55", rules.NOT_A_FILE),
        ("https://tenor.com/view/hockey-goal-123", rules.NOT_A_FILE),
        ("https://www.tenor.com/view/hockey-goal-123", rules.NOT_A_FILE),
        ("https://giphy.com/gifs/hockey-abc", rules.NOT_A_FILE),
    ],
)
def test_invalid_urls(url, error):
    assert rules.validate_gif_url(url) == error


def test_decision_for():
    assert rules.decision_for("✅") == rules.APPROVED
    assert rules.decision_for("❌") == rules.DENIED
    assert rules.decision_for("👍") is None


def test_every_event_has_a_label():
    assert all(rules.event_label(k) != k for k in GIF_EVENT_KEYS)
    assert rules.event_label("other") == "other"


def test_is_gif_page():
    assert rules.is_gif_page("https://klipy.com/gifs/colorado-avalanche-avalanche-55")
    assert rules.is_gif_page("https://www.tenor.com/view/goal-123")
    assert rules.is_gif_page("https://giphy.com/gifs/hockey-abc")
    assert not rules.is_gif_page("https://media.tenor.com/abc/goal.gif")
    assert not rules.is_gif_page("https://klipy.com/x/goal.mp4")
    assert not rules.is_gif_page("https://i.imgur.com/abc.gif")
    assert rules.is_gif_page("https://tenor.com/view/goal-123.gifv")  # .gifv is a page
