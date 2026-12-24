from datetime import UTC, datetime

import pytest

from vezina.moderation.detectors import MessageInfo, Severity, UserHistory
from vezina.moderation.piracy import PiracyLinkDetector, links_with_paths, split_rules
from vezina.moderation.wordlists import Wordlists

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)


def msg(content: str) -> MessageInfo:
    return MessageInfo(7, 1, 10, content, (), T0, datetime(2020, 1, 1, tzinfo=UTC))


@pytest.fixture(scope="module")
def detector():
    return PiracyLinkDetector(Wordlists.load().piracy_domains)


def test_split_rules():
    domains, paths = split_rules(
        ["StreamEast.ga", "www.ppv.st", "reddit.com/r/Piracy/", "https://old.reddit.com/r/x"]
    )
    assert domains == {"streameast.ga", "ppv.st"}
    assert paths == {"reddit.com": ("/r/piracy",), "old.reddit.com": ("/r/x",)}


def test_links_with_paths():
    text = "see [here](<https://Old.Reddit.com/r/Piracy/?sort=new>) or reddit.com/r/nhl."
    assert links_with_paths(text) == [("old.reddit.com", "/r/piracy"), ("reddit.com", "/r/nhl")]


@pytest.mark.parametrize(
    ("text", "entry"),
    [
        # the path rules read links as a browser does, like the domain rules
        ("https://reddit.com/r/./piracy", "reddit.com/r/piracy"),
        ("https://reddit.com/r/%2e/piracy", "reddit.com/r/piracy"),
        ("https://reddit.com/r/hockey/../PIRACY/", "reddit.com/r/piracy"),
        ("https://reddit.com/r/%70iracy", "reddit.com/r/piracy"),
        ("https://reddit.com/r/%2570iracy", "reddit.com/r/piracy"),  # encoded twice
        ("https://reddit.com\\r\\piracy", "reddit.com/r/piracy"),
        ("https://re\u200bddit.com/r/piracy", "reddit.com/r/piracy"),  # zero-width space
        ("https://re\u034fddit.com/r/piracy", "reddit.com/r/piracy"),  # grapheme joiner
        ("https://reddit\u3002com/r/piracy", "reddit.com/r/piracy"),  # ideographic full stop
        ("https://reddit\uff0ecom/r/piracy", "reddit.com/r/piracy"),  # fullwidth full stop
        ("https://google.com/url?q=https%3A%2F%2Freddit.com%2Fr%2Fpiracy", "reddit.com/r/piracy"),
        ("https://rentry.co/%64addylivehd", "rentry.co/daddylivehd"),
        ("beacons.ai/./streamcorner", "beacons.ai/streamcorner"),
    ],
)
def test_path_rules_see_through_url_obfuscation(detector, text, entry):
    assert detector.find(text) == entry


@pytest.mark.parametrize(
    "text",
    [
        "https://reddit.com/r/piracy/../hockey",
        "https://reddit.com/r/%70iracymemes",
        "https://reddit.com/r/hockey?next=/r/piracy",
    ],
)
def test_path_rules_read_the_path_the_browser_opens(detector, text):
    assert detector.find(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "game is on https://v2.streameast.ga/nhl/oilers-vs-flames",
        "try methstreams... jk, www.thestreameast.su",
        "ppv.st has it",
        "[stream](https://v5.gostreameast.link)",
        "||onhockey.tv||",
        "reddit.com/r/piracy",
        "https://www.reddit.com/r/Piracy/comments/abc/blackouts",
        "<https://old.reddit.com/r/PIRACY>",
        "**new.reddit.com/r/piratedgames/wiki**",
    ],
)
def test_piracy_links_warn(detector, text):
    verdict = detector.check(msg(text), UserHistory())
    assert verdict is not None
    assert verdict.severity is Severity.WARN
    assert verdict.detector == "piracy_link"
    assert verdict.message_ids == (7,)


@pytest.mark.parametrize(
    "text",
    [
        "I think reddit might be able to help with that",
        "check r/piracy",  # no link: the shy hint the warning suggests
        "https://www.reddit.com/r/hockey/comments/abc",
        "https://reddit.com/r/piracymemes",
        "https://pluto.tv/live-tv and https://www.nhl.com/gamecenter",
        "https://github.com/foo/bar https://www.youtube.com/watch?v=x",
        "https://rentry.co/other-notes",
        "east coast streams are fine",
    ],
)
def test_other_links_pass(detector, text):
    assert detector.check(msg(text), UserHistory()) is None


def test_dataset_has_no_generic_hosts():
    domains, paths = split_rules(Wordlists.load().piracy_domains)
    generic = {"reddit.com", "github.com", "discord.com", "youtube.com", "twitch.tv", "t.me"}
    assert not domains & (generic | {"google.com", "pluto.tv", "nhl.com", "rentry.co"})
    assert "/r/piracy" in paths["reddit.com"]
    assert {"streameast.ga", "gostreameast.link"} <= domains


def test_name_rules_follow_site_families_to_new_domains():
    d = PiracyLinkDetector(["name:streameast", "reddit.com/r/piracy"])
    for text in ("streameast.app has it", "https://v5.thestreameast.to/nhl", "gostreameast.link"):
        assert d.find(text) == "name:streameast", text
    assert d.find("https://example.com/streameast") is None  # path, not host
    assert d.find("upstream.east.com") is None
    assert d.find("streameast") is None  # not a host
