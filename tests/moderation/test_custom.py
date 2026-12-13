import pytest

from vezina.moderation import custom
from vezina.moderation.wordlists import Wordlists

WORDS = Wordlists(
    severe=frozenset({"badword"}),
    report=frozenset({"fight me"}),
    phishing_domains=frozenset(),
    slurs=frozenset({"slurword"}),
    nsfw=frozenset({"lewdword"}),
    profanity=frozenset({"darn", "heck"}),
    custom_add=frozenset({"oldword"}),
)


@pytest.mark.parametrize(
    ("raw", "stored"),
    [("  New   Word ", "new word"), ("FOO", "foo"), (r"re:\bAb+c\b", r"re:\bAb+c\b")],
)
def test_clean_term(raw, stored):
    assert custom.clean_term(raw) == stored


@pytest.mark.parametrize("raw", ["", "ho", "a b", "-word", "#word", "re:(", "x" * 101])
def test_clean_term_rejects(raw):
    with pytest.raises(custom.TermError):
        custom.clean_term(raw)


def test_add_appends_a_new_word():
    change = custom.add(["# header"], "newword", WORDS)
    assert change.changed and change.lines == ["# header", "newword"]


def test_add_restores_a_removed_word_by_deleting_its_line():
    change = custom.add(["-slurword", "other"], "slurword", WORDS)
    assert change.changed and change.lines == ["other"]
    assert "Restored" in change.message


def test_add_skips_words_already_blocked():
    change = custom.add([], "b@dword", WORDS)
    assert not change.changed and "severe.txt" in change.message
    assert "||badword||" in change.message  # spoilered even in the ephemeral reply
    assert not custom.add(["oldword"], "oldword", WORDS).changed


def test_add_a_counted_word_blocks_it():
    assert custom.add([], "heck", WORDS).lines == ["heck"]


def test_remove_deletes_a_custom_word():
    change = custom.remove(["oldword", "x"], "oldword", WORDS)
    assert change.changed and change.lines == ["x"]


def test_remove_switches_shipped_terms_off():
    change = custom.remove([], "slurword", WORDS)
    assert change.changed and change.lines == ["-slurword"] and "slurs.txt" in change.message
    assert not custom.remove(["-slurword"], "slurword", WORDS).changed


def test_remove_points_at_the_listed_term():
    change = custom.remove([], "b4dword", WORDS)
    assert not change.changed and "||badword||" in change.message
    assert custom.remove([], "nothing", WORDS).message == "Not on any list."


def test_check_names_each_list():
    found = custom.check(WORDS, "slurword, darn darn, fight me")
    assert found == [("slurs", "slurword"), ("report", "fight me"), ("profanity", "2x")]
    assert custom.check(WORDS, "nice goal") == []


def test_check_applies_removals():
    words = Wordlists(
        severe=frozenset({"badword"}), report=frozenset(), phishing_domains=frozenset(),
        custom_remove=frozenset({"badword"}),
    )  # fmt: skip
    assert custom.check(words, "badword") == []


def test_read_missing_file_gives_header_and_write_is_atomic(tmp_path):
    path = custom.custom_path(tmp_path / "datasets")
    lines = custom.read_lines(path)
    assert lines and all(line.startswith("#") for line in lines)
    custom.write_lines(path, [*lines, "newword", "-slurword"])
    assert custom.read_lines(path)[-2:] == ["newword", "-slurword"]
    assert [p.name for p in path.parent.iterdir()] == ["custom.txt"]  # no temp file left


def test_written_file_loads_as_custom_lists(tmp_path):
    for name in ("severe.txt", "report.txt"):
        (tmp_path / name).write_text("")
    (tmp_path / "slurs.txt").write_text("slurword\n")
    path = custom.custom_path(tmp_path)
    lines = custom.add(custom.read_lines(path), "newword", WORDS).lines
    lines = custom.remove(lines, "slurword", WORDS).lines
    custom.write_lines(path, lines)
    words = Wordlists.load(tmp_path)
    assert words.custom_add == {"newword"} and words.custom_remove == {"slurword"}
    assert words.pg13 == {"newword"}
