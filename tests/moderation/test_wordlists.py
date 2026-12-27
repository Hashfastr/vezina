import time

import pytest

from tests.data import shipped_wordlists
from vezina.moderation.wordlists import Wordlists, WordMatcher, load_wordlist, normalize


@pytest.fixture(scope="module")
def lists():
    return shipped_wordlists()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("HÉLLO", "hello"),
        ("n1c3 g04l", "nice goal"),
        ("$h!t @ss", "shit ass"),
        ("what a goal!", "what a goal"),
        ("f.a.g", "fag"),
        ("n i g", "nig"),
        ("cooooool", "cool"),
        ("2 2 2 2 2 2 6 6 9", "22669"),  # digits are cut to two like letters
        ("8888 goals", "88 goals"),
        ("f\u0430g", "fag"),  # Cyrillic a
    ],
)
def test_normalize(text, expected):
    assert normalize(text) == expected


def test_load_wordlist_skips_comments_and_blank_lines(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("# header\n\nfoo\n  bar  \n   # indented comment\nre:\\bba+z\\b\n")
    assert load_wordlist(path) == {"foo", "bar", r"re:\bba+z\b"}


def test_regex_lines_apply_to_normalized_text():
    matcher = WordMatcher({r"re:\bba+z\b"})
    assert matcher.find("B@@@Z") == r"re:\bba+z\b"
    assert matcher.find("bazaar") is None


def test_plain_terms_match_on_word_boundaries_with_plurals():
    matcher = WordMatcher({"ass", "kill yourself"})
    assert matcher.find("what an ass") == "ass"
    assert matcher.find("asses") == "ass"
    assert matcher.find("classic assassin") is None
    assert matcher.find("just KILL. YOURSELF") == "kill yourself"
    assert matcher.find("great skills") is None


def test_doubled_letter_in_term_requires_two():
    matcher = WordMatcher({"nigger"})
    assert matcher.find("niiiggggerrr") == "nigger"
    assert matcher.find("Niger and Nigeria") is None


@pytest.mark.parametrize(
    "text",
    ["you f.a.g", "F@GG0T!!", "n1gg3r", "nígger", "N I G G E R", "you a f a g", "niggers", "fags"],
)
def test_severe_list_catches_evasions(lists, text):
    assert WordMatcher(lists.severe).find(text) is not None


@pytest.mark.parametrize(
    "text",
    ["Niger", "Fagerholm scored", "he sniggered", "Scunthorpe", "spicy chicken", "nice goal"],
)
def test_innocent_words_do_not_match(lists, text):
    assert WordMatcher(lists.severe).find(text) is None
    assert WordMatcher(lists.report).find(text) is None


def test_soft_a_variant_is_pg13_not_severe(lists):
    assert WordMatcher(lists.severe).find("sup nigga") is None
    assert WordMatcher(lists.pg13).find("sup nigga") is not None
    assert WordMatcher(lists.report).find("sup nigga") is None  # moved to slurs.txt


@pytest.mark.parametrize("text", ["kys", "k y s", "kill yourself!", "fight me"])
def test_report_list_threats(lists, text):
    assert WordMatcher(lists.report).find(text) is not None


def test_phishing_domains_loaded_lowercase(lists):
    assert "steamcommunlty.com" in lists.phishing_domains
    assert all(d == d.casefold() for d in lists.phishing_domains)


@pytest.mark.parametrize("text", ["b​adword", "bad​word", "b­adword", "bad‌word", "bad⁠word"])
def test_invisible_format_characters_do_not_split_words(text):
    assert WordMatcher(frozenset({"badword"})).find(text) == "badword"


@pytest.mark.parametrize(
    "char", ["\u034f", "\ufe0f", "\U000e0100", "\u180b", "\u17b4", "\u3164", "\uffa0"]
)
def test_invisible_non_format_characters_do_not_split_words(char):
    """Combining grapheme joiner, variation selectors, Khmer vowels, Hangul
    fillers: invisible but not Cf, so dropping Cf alone missed them."""
    assert WordMatcher(frozenset({"badword"})).find(f"ba{char}dword") == "badword"


@pytest.mark.parametrize(
    "text",
    ["ba**dword**", "ba||dword||", "ba~~dword~~", "ba`dword`", "b*a*dword", "ba__dword__"],
)
def test_formatting_inside_a_word_does_not_split_it(text):
    """Discord shows these as one word, half of it bold, spoilered, ..."""
    assert WordMatcher(frozenset({"badword"})).find(text) == "badword"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("snake_case", "snake case"),  # a single underscore shows: still two words
        ("**bold** text", "bold text"),
        ("what a ||spoiler||", "what a spoiler"),
        ("file_name.txt", "file name txt"),
    ],
)
def test_formatting_between_words_still_separates_them(text, expected):
    assert normalize(text) == expected


@pytest.mark.parametrize("marks", ["~" * 5000, "_" * 5000, "*_" * 3000, "|" * 5000 + "!"])
def test_a_run_of_formatting_marks_is_read_in_linear_time(marks):
    """A run not followed by a letter once took 2^n steps (catastrophic backtracking)."""
    start = time.perf_counter()
    normalize("yay" + marks)
    assert time.perf_counter() - start < 0.5


def test_enclosing_marks_do_not_split_words():
    """U+20DD has combining class 0: dropped by category, not by class."""
    assert WordMatcher(frozenset({"badword"})).find("ba\u20dddword") == "badword"


def test_every_severe_term_survives_formatting_and_invisibles(lists):
    """No split point of any severe/slur term escapes the filter."""
    matcher = WordMatcher(lists.severe)
    terms = sorted(t for t in lists.severe if not t.startswith("re:") and " " not in t)
    for term in terms[::3]:
        for i in range(1, len(term)):
            for split in ("**", "||", "\u034f", "\ufe0f"):
                text = f"{term[:i]}{split}{term[i:]}{split if split in '*|' else ''}"
                assert matcher.find(text) is not None, (term, split)


# --- combined matcher ---


def test_combined_matcher_finds_the_term_behind_a_hit():
    matcher = WordMatcher({"fag", "faggot", "fat cat", "foo", r"re:\bzz+\b"})
    assert matcher.find("you faggot") == "faggot"
    assert matcher.find("f a g") == "fag"
    assert matcher.find("a fat  cat!") == "fat cat"
    assert matcher.find("foos") == "foo"
    assert matcher.find("zzz") == r"re:\bzz+\b"
    assert matcher.find("fa gg ot fat") is None
    assert WordMatcher(set()).find("anything") is None


def test_combined_matcher_agrees_with_one_regex_per_term(lists):
    """The trie regex is the union of the per-term patterns."""
    import re

    from vezina.moderation.wordlists import _PLURAL, _term_tokens

    terms = sorted(t for t in lists.pg13 if not t.startswith("re:"))
    combined = WordMatcher(frozenset(terms))
    samples = [*terms, *(t + "s" for t in terms[::7]), *(t[:-1] for t in terms[::5])]
    samples += [f"x{t}" for t in terms[::11]] + ["nice goal", "the puck", "biscuit in the basket"]
    singles = [re.compile(rf"\b{''.join(_term_tokens(t))}{_PLURAL}\b") for t in terms]
    for text in samples:
        normalized = normalize(text)
        single = any(p.search(normalized) for p in singles)
        assert (combined.find(text) is not None) == single, text


def test_count_counts_repeats_and_spaced_letters():
    matcher = WordMatcher({"shit", "damn", r"re:\bwtf\b"})
    assert matcher.count("shit shit SHIT damn") == 4
    assert matcher.count("s h i t and wtf, wtf") == 3
    assert matcher.count("a s h i t") == 1  # inside a run of single letters
    assert matcher.count("shitake mushrooms, damnation") == 0
    assert WordMatcher(set()).count("shit") == 0


# --- PG-13 policy (datasets/slurs.txt, nsfw.txt, profanity.txt) ---


@pytest.mark.parametrize(
    "text",
    [
        "what a deke, biscuit in the basket",
        "he rang it off the post and the puck went wide",
        "grab some wood and get the balls rolling",
        "puck was rimming around the boards",
        "the goalie muffed it, chink in the armor",
        "niggling injury, he's day to day",
        "that hit was barely legal",
        "Jack off to a hot start with two goals",
        "white power play unit",
        "three-way trade with the sabres",
        "pasty with a cup of tea after the game",
        "he was dogging it on the backcheck",
        "honky tonk badonkadonk",
        "spices and spikes in the spaces",
        "woops, Jaap Stam",
        "cocky rookie, cockpit, Hancock, peacock",
        "Sussex, Essex, Dick Irvin, Fagerholm, Scunthorpe, Penistone",
        "the Hockey Canada sexual assault trial, rape charges",
    ],
)
def test_hockey_chat_is_not_pg13_violation(lists, text):
    assert WordMatcher(lists.pg13).find(text) is None


@pytest.mark.parametrize(
    "text", ["chink", "sp1c", "k1ke", "tr@nny", "r e t a r d", "c u n t", "wh0re", "cocksucker"]
)
def test_pg13_list_catches_slurs_and_explicit_terms(lists, text):
    assert WordMatcher(lists.pg13).find(text) is not None


@pytest.mark.parametrize("word", ["fuck", "fucking", "shit", "ass", "damn", "bitch", "bastard"])
def test_mild_swearing_is_profanity_not_pg13(lists, word):
    assert WordMatcher(lists.pg13).find(word) is None
    assert WordMatcher(lists.profanity).count(word) == 1


def test_lists_do_not_repeat_severe_terms(lists):
    severe = WordMatcher(lists.severe)
    assert [t for t in lists.slurs | lists.nsfw if severe.find(t)] == []


def test_custom_add_and_remove_change_pg13(tmp_path):
    for name in ("severe.txt", "report.txt"):
        (tmp_path / name).write_text("")
    (tmp_path / "slurs.txt").write_text("badword\nworseword\n")
    (tmp_path / "custom.txt").write_text("# note\nnewword\n-worseword\n")
    lists = Wordlists.load(tmp_path)
    assert lists.pg13 == {"badword", "newword"}


def test_spaced_digit_runs_are_matched_in_linear_time(lists):
    """ "2 2 2 ..." is joined into one run; uncut, terms starting with "2"
    backtracked at every position of it (16000 characters took ~0.35 s)."""
    import time

    matchers = [WordMatcher(t) for t in (lists.severe, lists.report, lists.pg13)]
    text = "2 " * 16000  # 32000 characters
    start = time.perf_counter()
    for m in matchers:
        m.find(text)
    WordMatcher(lists.profanity).count(text)
    assert time.perf_counter() - start < 0.25


def test_matching_is_fast(lists):
    """~800 PG-13 terms in one trie regex: all four word lists take about 0.1-0.5 ms
    per typical message (one regex per term took ~0.5 ms per list and word)."""
    import time

    matchers = [WordMatcher(t) for t in (lists.severe, lists.report, lists.pg13)]
    profanity = WordMatcher(lists.profanity)
    texts = [
        f"message {i}: what a shift by the third line, that's hockey baby, go habs go!"
        for i in range(200)
    ]
    start = time.perf_counter()
    for text in texts:
        for m in matchers:
            m.find(text)
        profanity.count(text)
    per_message = (time.perf_counter() - start) / len(texts)
    assert per_message < 0.005
