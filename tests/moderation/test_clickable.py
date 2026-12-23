"""Which links Discord makes clickable: not in code, not defanged."""

import pytest

from vezina.moderation.clickable import clickable_text, clickable_urls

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
    ],
)
def test_quoted_links_are_not_clickable(text):
    assert clickable_urls(text) == set()


@pytest.mark.parametrize(
    "text",
    [
        "go to https://evil.example/x now",
        "[free nitro](https://evil.example/x)",
        "<https://evil.example/x>",
        "`code` then https://evil.example/x",
        "`unclosed https://evil.example/x",  # no closing backtick: no code span
    ],
)
def test_posted_links_are_clickable(text):
    assert clickable_urls(text) == {URL}


def test_clickable_text_keeps_the_rest():
    assert clickable_text("a `b` c hxxp://d e") == "a c e"


def test_clickable_text_is_linear_on_many_backticks():
    clickable_text("```" + "`a" * 5000)  # returns promptly (no catastrophic backtracking)
