import logging
import time
from collections import defaultdict, deque

import pytest

from vezina.moderation import custom, wordlists
from vezina.moderation.wordlists import (
    REGEX_PREFIX,
    REGEX_STRIKE_WINDOW,
    REGEX_STRIKES,
    SLOW_REGEX,
    Wordlists,
    WordMatcher,
    regex_problem,
)

REDOS = ["(a+)+$", "(a|aa)+$", "(x+x+)+y", "^(a|a?)+$"]


@pytest.fixture(autouse=True)
def fresh_regex_state(monkeypatch):
    monkeypatch.setattr(wordlists, "_timed_out", set())
    monkeypatch.setattr(wordlists, "_strikes", defaultdict(deque))
    wordlists._checked_regex.cache_clear()  # a bad entry is logged once per process


@pytest.mark.parametrize("pattern", REDOS)
def test_regex_problem_rejects_catastrophic_backtracking_quickly(pattern):
    start = time.perf_counter()
    assert regex_problem(pattern) == SLOW_REGEX
    assert time.perf_counter() - start < 0.5


def test_regex_problem_accepts_ordinary_and_shipped_regexes():
    words = Wordlists.load()
    shipped = [t for t in words.severe | words.pg13 | words.report if t.startswith(REGEX_PREFIX)]
    assert shipped
    for term in [*shipped, r"re:\bba+z\b", r"re:\bwh?at\s+(?:the|da)\b"]:
        assert regex_problem(term[len(REGEX_PREFIX) :]) is None, term
    assert (regex_problem("(") or "").startswith("Invalid regex")


@pytest.mark.parametrize("pattern", REDOS)
def test_wordlist_add_refuses_slow_regexes(pattern):
    with pytest.raises(custom.TermError, match="too long"):
        custom.clean_term(REGEX_PREFIX + pattern)


def test_stored_bad_regex_is_dropped_at_load_and_logged(caplog):
    with caplog.at_level(logging.WARNING, logger=wordlists.__name__):
        matcher = WordMatcher({"re:(a|aa)+$", "re:(", "badword"})
    assert matcher.find("a" * 40 + "!") is None
    assert matcher.find("badword") == "badword"
    assert "(a|aa)+$" in caplog.text and "dropped" in caplog.text


class _SlowPattern:
    def search(self, text, timeout=None):
        raise TimeoutError

    def findall(self, text, timeout=None):
        raise TimeoutError


def _slow_matcher(term):
    matcher = WordMatcher({term, "badword"})
    matcher._regexes = [(term, _SlowPattern())]  # type: ignore[list-item]
    return matcher


def test_regex_running_out_of_time_once_is_a_miss_not_a_drop(caplog):
    term = r"re:\bzz+\b"
    matcher = _slow_matcher(term)
    with caplog.at_level(logging.WARNING, logger=wordlists.__name__):
        assert matcher.find("a z z z") is None  # normalized text and a run: one strike
    assert [t for t, _ in matcher._regexes] == [term]
    assert len(wordlists._strikes[term]) == 1
    assert repr(term) in caplog.text and "no match" in caplog.text
    assert matcher.count("badword zzz") == 1
    assert WordMatcher({term}).find("zzz") == term  # not dropped for other matchers


def test_regex_timing_out_repeatedly_within_the_window_is_dropped(monkeypatch, caplog):
    term = r"re:\bzz+\b"
    now = [1000.0]
    monkeypatch.setattr(wordlists, "_clock", lambda: now[0])
    matcher = _slow_matcher(term)
    with caplog.at_level(logging.WARNING, logger=wordlists.__name__):
        for _ in range(REGEX_STRIKES - 1):
            assert matcher.find("zzz") is None
            now[0] += 60
        assert "DISABLED" not in caplog.text
        assert matcher.find("zzz") is None
    assert matcher._regexes == []
    assert any(r.levelno == logging.ERROR and "DISABLED" in r.getMessage() for r in caplog.records)
    assert WordMatcher({term}).find("zzz") is None  # stays off for later matchers


def test_regex_timeouts_spread_beyond_the_window_never_drop_it(monkeypatch):
    term = r"re:\bzz+\b"
    now = [1000.0]
    monkeypatch.setattr(wordlists, "_clock", lambda: now[0])
    matcher = _slow_matcher(term)
    for _ in range(REGEX_STRIKES * 3):
        assert matcher.find("zzz") is None
        now[0] += REGEX_STRIKE_WINDOW / (REGEX_STRIKES - 1) + 1
    assert [t for t, _ in matcher._regexes] == [term]


def test_regexes_scan_the_whole_long_text():
    matcher = WordMatcher({r"re:\bzz+\b", "badword"})
    assert matcher.find("go " * 10 + "zzz") == r"re:\bzz+\b"
    far = "go " * 1300  # 3900 characters of padding
    assert matcher.find(far + "zzz") == r"re:\bzz+\b"
    assert matcher.count(far + "zzz " + far + "zzz") == 2
    assert matcher.find(far + "badword") == "badword"
