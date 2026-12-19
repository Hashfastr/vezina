from datetime import UTC, datetime

import pytest

from vezina.moderation.detectors import MessageInfo, Severity, UserHistory
from vezina.moderation.vertical import VerticalSpamDetector, count_lines, structured, words

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
PARAGRAPH = "The Oilers looked much better in the third period than in the first two."


def msg(content: str) -> MessageInfo:
    return MessageInfo(7, 1, 10, content, (), T0, datetime(2020, 1, 1, tzinfo=UTC))


def check(content: str):
    return VerticalSpamDetector(blank_lines=5, short_lines=8).check(msg(content), UserHistory())


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("", 0),
        ("   \t", 0),
        ("** **", 0),
        ("_ _", 0),
        ("> ", 0),
        ("# ** **", 0),
        ("-# _ _", 0),
        ("|| ||", 0),
        ("\u200b\u200b", 0),
        ("\u2800 \u3164", 0),
        ("go", 1),
        (".", 1),
        ("🔥", 1),
        ("**GO OILERS**", 2),
        ("McDavid - Draisaitl - Hyman", 5),
    ],
)
def test_words(line, expected):
    assert words(line) == expected


@pytest.mark.parametrize(
    "content",
    [
        "hi" + "\n" * 7 + "there",  # 6 blank lines in a row
        "look\n" + "** **\n" * 6 + "down here",
        "a\n\u200b\n\u200b\n\u200b\n_ _\n> \n\u2800\nb",
        "spoiler below" + "\n_ _" * 5,  # trailing run counts fully
        "** **\n" * 10,
        "\n".join(["GO", "OILERS", "GO"] * 3),  # 9 one-word lines
        "\n".join(["we", "are", "so", "back", "", "lets", "go", "boys", "", "🔥", "🔥"]),
        "\n\n\n".join(["a", "b", "c", "d", "e", "f"]),  # 5 double gaps
    ],
)
def test_vertical_spam_warns(content):
    verdict = check(content)
    assert verdict is not None
    assert verdict.severity is Severity.WARN
    assert verdict.detector == "vertical_spam"
    assert verdict.message_ids == (7,)


@pytest.mark.parametrize(
    "content",
    [
        "\n\n".join([PARAGRAPH] * 4),  # paragraphs with single blank lines
        "\n\n".join(["Hey all,", PARAGRAPH, PARAGRAPH, PARAGRAPH, "Thanks!"]),
        "\n\n\n".join([PARAGRAPH] * 5),  # 4 double gaps
        "\n".join(["Lines tonight:", "Hyman - McDavid - Draisaitl", "a b c", "d e f"]),
        "```\n" + "x\n\n\n\n\n\n\n" * 3 + "```",  # code block
        "here:\n```py\n" + "a = 1\n" * 12 + "```\nthoughts?",
        "one line only",
        "two\nlines",
    ],
)
def test_normal_posts_pass(content):
    assert check(content) is None


LINEUP = """Oilers lines tonight:
Hyman - McDavid - Draisaitl
Holloway \u2013 Nugent-Hopkins \u2013 Arvidsson
Kapanen - Henrique - Perry
Janmark - Ryan - Brown
Nurse - Bouchard
Ekholm / Kulak
Kemp | Walman
Skinner
Pickard"""

STATS = "\n".join(
    [
        "McDavid this season:",
        "GP: 30",
        "G: 20",
        "A: 35",
        "P: 55",
        "+/-: 12",
        "PIM: 8",
        "TOI: 22:14",
        "FO%: 53.1",
    ]
)
TOP_TEN = "\n".join(["My top 10:", *(f"{i}. Player{i}" for i in range(1, 11))])


@pytest.mark.parametrize("content", [LINEUP, STATS, TOP_TEN, TOP_TEN.replace(". ", ") ")])
def test_lists_are_not_vertical_spam(content):
    assert check(content) is None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Hyman - McDavid - Draisaitl", True),
        ("Nurse / Bouchard", True),
        ("Kane, Hyman", True),
        ("GP: 30", True),
        ("1. McDavid", True),
        ("#3 Bouchard", True),
        ("Nugent-Hopkins", True),
        ("Skinner", False),
        ("- eggs", False),  # a bullet of one word is still one word
        ("🔥 🔥", False),
        ("GO OILERS", False),
        ("- - -", False),
    ],
)
def test_structured(line, expected):
    assert structured(line) is expected


def test_count_lines():
    counts = count_lines("a\n\n\n\nb\n\nc\n_ _")
    assert counts.extra_blank == 2 + 0 + 1
    assert counts.short == 3
