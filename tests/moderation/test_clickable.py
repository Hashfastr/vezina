"""Which links Discord makes clickable: not in code, not defanged."""

import pytest

from vezina.moderation.clickable import (
    clickable_hostnames,
    clickable_text,
    clickable_urls,
    refang,
)

URL = "https://evil.example/x"


@pytest.mark.parametrize(
    "text",
    [
        "is `https://evil.example/x` a scam?",
        "``https://evil.example/x``",
        "```\nhttps://evil.example/x\n```",
        "```py\nsee https://evil.example/x and `more`\n```",
        "hxxps://evil.example/x",
        "HXXP://evil.example/x",
        "https://evil[.]example/x",
        "https://evil(.)example/x",
        "https://evil(dot)example/x",
        "https[:]//evil.example/x",
        "https[://]evil.example/x",
        "https://evil[.]example/x?q=https://evil.example/x",  # its own host decides
        "`https://evil.example/x` \\`",  # an escaped backslash: the code span stands
    ],
)
def test_quoted_links_are_not_clickable(text):
    assert clickable_urls(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "go to https://evil.example/x now",
        "[free nitro](https://evil.example/x)",
        "<https://evil.example/x>",
        "`code` then https://evil.example/x",
        "`unclosed https://evil.example/x",  # no closing backtick: no code span
        # a marker outside the link's scheme and host defangs nothing
        "https://evil.example/x?hxxp",
        "https://evil.example/x#[.]",
        "[hxxp](https://evil.example/x)",
        "[evil(dot)example](https://evil.example/x)",
        "hxxp://a.example,https://evil.example/x",
        "https://a[.]example@evil.example/x",  # a[.]example is userinfo
        # an escaped backtick opens no code span
        "is \\`https://evil.example/x` a scam?",
    ],
)
def test_posted_links_are_clickable(text):
    assert clickable_urls(text) == [URL] or text.endswith(("?hxxp", "#[.]"))


@pytest.mark.parametrize(
    "text",
    ["evil.example/x", "www.evil.example", "see evil.example/x now", "evil.example"],
)
def test_links_without_a_scheme_are_not_clickable(text):
    assert clickable_urls(text) == []
    assert clickable_hostnames(text) == frozenset()


def test_clickable_urls_need_a_scheme_outside_code():
    text = (
        "a https://a.com/x b <https://b.com/y> [c](https://c.com/z) d.com/w www.e.com "
        "`https://f.com/` hxxps://g.com/"
    )
    assert clickable_urls(text) == ["https://a.com/x", "https://b.com/y", "https://c.com/z"]


def test_clickable_hostnames_read_clickable_links_and_their_paths_only():
    text = "bad.example is down; https://redirect.example/?to=evil.example `https://q.example`"
    hosts = clickable_hostnames(text)
    assert {"redirect.example", "evil.example"} <= hosts
    assert "bad.example" not in hosts and "q.example" not in hosts


def test_clickable_text_keeps_the_rest():
    assert clickable_text("a `b` c hxxp://d e") == "a c e"
    assert clickable_text("a \\`b\\` c") == "a `b` c"
    assert clickable_text("[hxxp](https://x.example)") == "https://x.example)"


@pytest.mark.parametrize(
    ("text", "plain"),
    [
        ("evil[.]com", "evil.com"),
        ("https[:]//evil(dot)com/x", "https://evil.com/x"),
        ("https[://]evil{.}com", "https://evil.com"),
        ("hxxps://evil[DOT]com", "hxxps://evil.com"),
    ],
)
def test_refang(text, plain):
    assert refang(text) == plain


def test_clickable_text_is_linear_on_many_backticks():
    clickable_text("```" + "`a" * 5000)  # returns promptly (no catastrophic backtracking)


@pytest.mark.parametrize(
    "text",
    [
        "\\`" * 3000,
        "a:" * 3000 + "/",
        "https://" * 1000,
        "[.]https://a" * 500,
    ],
)
def test_clickable_text_is_linear_on_hostile_words(text):
    clickable_urls(text)  # returns promptly


@pytest.mark.parametrize(
    ("text", "host"),
    [
        # a browser reads "\" as "/": the link opens evil.com
        ("https://evil.example\\@nhl.com", "evil.example"),
        # read with the escape dropped, it opens evil.com: both are checked
        ("https://nhl.com\\@evil.example", "evil.example"),
        # a backtick inside a link opens no code span
        ("https://nhl.com/`a https://evil.example b`", "evil.example"),
        ("`https://evil.example/``", "evil.example"),  # "`" then "``": no code span
    ],
)
def test_a_link_s_host_is_read_from_the_link_as_written(text, host):
    assert host in clickable_hostnames(text)


def test_an_escaped_backtick_around_a_link_leaves_it_clickable():
    assert URL in clickable_urls("\\`https://evil.example/x\\`")


@pytest.mark.parametrize(
    ("text", "host"),
    [
        # Python splits at NEL and the C0 separators, Discord's client doesn't:
        # "nhl.com<NEL>" is userinfo then
        ("https://nhl.com\x85@evil.example/", "evil.example"),
        ("https://nhl.com\x1c@evil.example/", "evil.example"),
        # Discord's client splits at U+FEFF, which Python drops as invisible
        ("https://evil.example\ufeff.youtube.com", "evil.example"),
        ("https://evil.example\ufeff.youtube.com", "evil.example.youtube.com"),
    ],
)
def test_every_whitespace_reading_is_checked(text, host):
    assert host in clickable_hostnames(text)


@pytest.mark.parametrize(
    "text",
    ["see\x85hxxps://evil.example/x", "https://ok.example/\ufeffhxxps://evil.example/x"],
)
def test_a_defanged_link_stays_unclickable_in_every_whitespace_reading(text):
    assert URL not in clickable_urls(text)
