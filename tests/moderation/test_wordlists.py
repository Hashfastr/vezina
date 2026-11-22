import pytest

from vezina.moderation.wordlists import Wordlists, WordMatcher, load_wordlist, normalize


@pytest.fixture(scope="module")
def lists():
    return Wordlists.load()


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


def test_soft_a_variant_is_report_not_severe(lists):
    assert WordMatcher(lists.severe).find("sup nigga") is None
    assert WordMatcher(lists.report).find("sup nigga") == "nigga"


@pytest.mark.parametrize("text", ["kys", "k y s", "kill yourself!", "fight me"])
def test_report_list_threats(lists, text):
    assert WordMatcher(lists.report).find(text) is not None


def test_phishing_domains_loaded_lowercase(lists):
    assert "steamcommunlty.com" in lists.phishing_domains
    assert all(d == d.casefold() for d in lists.phishing_domains)


@pytest.mark.parametrize("text", ["b​adword", "bad​word", "b­adword", "bad‌word", "bad⁠word"])
def test_invisible_format_characters_do_not_split_words(text):
    assert WordMatcher(frozenset({"badword"})).find(text) == "badword"
