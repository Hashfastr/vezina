"""WordMatcher.counts: count() per list term (the swear jar's per-word counts)."""

from collections import Counter

import pytest

from tests.data import shipped_wordlists
from vezina.config import ModerationConfig
from vezina.moderation.detectors import ExcessCussingDetector, build_detectors
from vezina.moderation.wordlists import Wordlists, WordMatcher


@pytest.fixture(scope="module")
def profanity():
    return WordMatcher(shipped_wordlists().counted_profanity)


CORPUS = [
    "shit shit fuck",
    "SHITS and fuckers",
    "$h!t happens, @ss",
    "fück this, dámn",
    "s h i t",
    "a s h i t",
    "s h i t s h i t",
    "f u c k i n g hell",
    "shiiiiit fuuuuck",
    "you son of a bitch, sonofabitch",
    "what the fuck, wtf",
    "f.u.c.k and f**k**ing",
    "bullshit horseshit batshit",
    "shitake mushrooms, classic damnation, Dick Irvin",
    "nice goal",
    "",
    "ana s s",
    "x s h i t ass y",
]


@pytest.mark.parametrize("text", CORPUS)
def test_counts_add_up_to_count(profanity, text):
    assert sum(profanity.counts(text).values()) == profanity.count(text)


def test_counts_add_up_over_every_listed_term(profanity):
    """Each term plain, plural, spaced out, glued to others and in a letter run."""
    terms = sorted(t for t in profanity.terms if not t.startswith("re:"))
    for i, term in enumerate(terms):
        other = terms[(i * 7 + 3) % len(terms)]
        for text in (
            f"{term} {term}s",
            " ".join(term),
            f"x {' '.join(term)} {' '.join(other)} y",
            f"{term}{other} {other}-{term}",
            f"a {' '.join(term + other)}",
        ):
            assert sum(profanity.counts(text).values()) == profanity.count(text), text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("shit shit fuck", {"shit": 2, "fuck": 1}),
        ("SHITS and fuckers", {"shit": 1, "fucker": 1}),  # plural suffixes
        ("$h!t", {"shit": 1}),  # leetspeak
        ("fück", {"fuck": 1}),  # accents
        ("s h i t", {"shit": 1}),  # spaced letters
        ("a s h i t", {"shit": 1}),  # inside a run of single letters
        ("shiiiiit", {"shit": 1}),  # repeated letters
        ("you son of a bitch", {"son of a bitch": 1}),  # multi-word term
        ("f u c k i n g hell", {"fucking": 1, "hell": 1}),
        ("what the fuck, wtf", {"fuck": 1, "wtf": 1}),
        ("shitake mushrooms, classic", {}),  # word boundaries
    ],
)
def test_counts_per_term(profanity, text, expected):
    assert profanity.counts(text) == Counter(expected)


def test_regex_entries_count_under_their_own_term():
    matcher = WordMatcher({"shit", r"re:\bwtf+\b"})
    text = "wtf wtfff, shit"
    assert matcher.counts(text) == Counter({r"re:\bwtf+\b": 2, "shit": 1})
    assert matcher.count(text) == 3


def test_matcher_knows_its_terms():
    assert WordMatcher({"shit", "damn"}).terms == {"shit", "damn"}


def test_wordlist_removed_terms_are_not_counted():
    words = Wordlists(
        severe=frozenset(),
        report=frozenset(),
        phishing_domains=frozenset(),
        profanity=frozenset({"shit", "damn"}),
        custom_remove=frozenset({"damn"}),
    )
    assert words.counted_profanity == {"shit"}
    detectors = build_detectors(ModerationConfig(), words)
    (cussing,) = (d for d in detectors if isinstance(d, ExcessCussingDetector))
    assert cussing.matcher.counts("damn shit damn") == Counter({"shit": 1})
