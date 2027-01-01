import pytest

from vezina.games.underdog import underdog_text, winner_chance

# decimal odds in thousandths: 2650 is +165, 1500 is -200
BOOKS = {"a/dk": {"CAR": 2650, "EDM": 1500}, "a/fd": {"CAR": 2600, "EDM": 1520}}


def test_winner_chance_removes_the_margin_and_averages_the_books():
    chance = winner_chance("CAR", "EDM", BOOKS)
    assert chance is not None and 0.36 < chance < 0.37
    assert winner_chance("EDM", "CAR", {"x": {"EDM": 1909, "CAR": 1909}}) == pytest.approx(0.5)


def test_winner_chance_skips_books_missing_a_side():
    assert winner_chance("CAR", "EDM", {"x": {"CAR": 2650}}) is None
    assert winner_chance("CAR", "EDM", {}) is None
    mixed = {"x": {"CAR": 2650}, **BOOKS}
    assert winner_chance("CAR", "EDM", mixed) == winner_chance("CAR", "EDM", BOOKS)


def test_underdog_text_for_a_big_enough_upset_only():
    assert underdog_text("CAR", "EDM", BOOKS, 0.40) == "UNDERDOG WIN · CAR +163"
    assert underdog_text("CAR", "EDM", BOOKS, 0.30) == ""  # not enough of an underdog
    assert underdog_text("EDM", "CAR", BOOKS, 0.40) == ""  # the favourite won
    assert underdog_text(None, "CAR", BOOKS, 0.40) == ""  # no winner
    assert underdog_text("CAR", "EDM", {}, 0.40) == ""  # no odds
