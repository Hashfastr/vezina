from datetime import UTC, datetime

import pytest

from vezina.feeds.fetch import FeedEntry
from vezina.feeds.render import NEUTRAL_COLOUR, TITLE_MAX, entry_embed, title_key
from vezina.nhl.teams import team

WHEN = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)


def make(**kw) -> FeedEntry:
    base = dict(
        id="1",
        title="Big trade",
        link="https://news.example.com/a",
        published=WHEN,
        summary="Details",
        image_url="https://img.example.com/x.png",
    )
    return FeedEntry(**{**base, **kw})


def test_full_entry_with_team():
    embed = entry_embed(make(), team("TOR"), "https://feeds.example.org/rss")
    assert embed.title == "Big trade"
    assert embed.url == "https://news.example.com/a"
    assert embed.description == "Details"
    assert embed.image.url == "https://img.example.com/x.png"
    assert embed.timestamp == WHEN
    assert embed.colour is not None and embed.colour.value == team("TOR").color
    assert embed.footer.text == "feeds.example.org"


def test_neutral_colour_and_link_host_footer():
    embed = entry_embed(make(), None)
    assert embed.colour is not None and embed.colour.value == NEUTRAL_COLOUR
    assert embed.footer.text == "news.example.com"


def test_long_title_truncated():
    embed = entry_embed(make(title="word " * 100), None)
    assert embed.title is not None
    assert len(embed.title) <= TITLE_MAX
    assert embed.title.endswith("…")


def test_missing_fields():
    embed = entry_embed(make(title="", link="", published=None, summary="", image_url=None), None)
    assert embed.title == "Untitled"
    assert embed.url is None
    assert embed.description is None
    assert embed.timestamp is None
    assert embed.image.url is None
    assert embed.footer.text is None


def test_unsafe_links_and_markdown_are_dropped():
    from datetime import datetime

    from vezina.feeds.fetch import FeedEntry
    from vezina.feeds.render import entry_embed

    entry = FeedEntry(
        "1",
        "Statement",
        "javascript:alert(1)",
        datetime(2026, 1, 1),
        "[NHL statement](https://phish.example) **now**",
        "data:image/png;base64,xx",
    )
    embed = entry_embed(entry, None)
    assert embed.url is None and embed.image.url is None
    assert embed.description is not None
    assert embed.description.startswith("\\[NHL statement]")  # no masked link
    assert "\\*\\*now" in embed.description


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Nelson has hat trick, Avalanche stay hot", "nelson has hat trick,  Avalanche stay hot."),
        ("McDavid\u2019s streak hits 21", "McDavid's streak hits 21"),
        ("Celebrini scores!", "celebrini scores"),
    ],
)
def test_title_key_treats_copies_of_a_headline_alike(a, b):
    assert title_key(a) == title_key(b) is not None


def test_title_key_keeps_different_headlines_apart():
    assert title_key("Flames at Sharks projected lineups") != title_key(
        "Sharks at Flames projected lineups"
    )
    assert title_key("") is None and title_key("  ...  ") is None and title_key(None) is None
