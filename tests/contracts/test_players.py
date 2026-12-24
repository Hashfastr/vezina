import string
import time
from itertools import islice, product

import pytest

from vezina.contracts.players import (
    MAX_QUERY_LENGTH,
    Player,
    PlayerIndex,
    _query,
    dumps,
    first_names,
    last_names,
    loads,
    normalize,
    parse_roster,
)


def p(nhl_id, first, last, team="TOR", position="C", number=None):
    return Player(nhl_id, first, last, team, position, number)


PLAYERS = [
    p(1, "Quinn", "Hughes", "MIN", "D", 43),
    p(2, "Jack", "Hughes", "NJD", "C", 86),
    p(3, "Luke", "Hughes", "NJD", "D", 43),
    p(4, "Connor", "McDavid", "EDM", "C", 97),
    p(5, "Kyle", "Connor", "WPG", "L", 81),
    p(6, "Connor", "Bedard", "CHI", "C", 98),
    p(7, "Tim", "Stützle", "OTT", "C", 18),
    p(8, "J.T.", "Miller", "NYR", "C", 8),
    p(9, "Zachary", "Bolduc", "MTL", "C", 76),
    p(10, "Ryan", "O'Reilly", "NSH", "C", 90),
    p(11, "Egor", "Chinakhov", "PIT", "R", 59),
    p(12, "Elias", "Pettersson", "VAN", "C", 40),
    p(13, "Elias", "Pettersson", "VAN", "D", 25),
    p(14, "Oliver", "Ekman-Larsson", "TOR", "D", 95),
]
INDEX = PlayerIndex(PLAYERS)


def resolved(text):
    r = INDEX.resolve(text)
    return r.player.nhl_id if r.player else None


def candidates(text):
    return {pl.nhl_id for pl in INDEX.resolve(text).candidates}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("J.T. O'Reilly", "jt oreilly"),
        ("Tim Stützle", "tim stutzle"),
        ("Ekman-Larsson", "ekman larsson"),
        ("  QUINN   hughes ", "quinn hughes"),
    ],
)
def test_normalize(text, expected):
    assert normalize(text) == expected


@pytest.mark.parametrize(
    ("text", "nhl_id"),
    [
        ("quinn hughes", 1),
        ("Quinn Hughes", 1),
        ("quin hughs", 1),  # typos
        ("q hughes", 1),  # an initial
        ("mcdavid", 4),  # a last name alone
        ("mcdaivd", 4),
        ("connor mcd", 4),  # prefixes
        ("stutzle", 7),  # no accent
        ("jt miller", 8),  # no dots
        ("j.t. miller", 8),
        ("zach bolduc", 9),  # a short first name
        ("oreilly", 10),
        ("ryan o reilly", 10),
        ("yegor chinakhov", 11),  # another transliteration
        ("ekman larsson", 14),
        ("4", 4),  # an autocomplete choice (the NHL id)
    ],
)
def test_resolve_one_player(text, nhl_id):
    assert resolved(text) == nhl_id


def test_shared_last_name_lists_the_players():
    assert resolved("hughes") is None
    assert candidates("hughes") == {1, 2, 3}


def test_namesakes_are_listed():
    assert candidates("elias pettersson") == {12, 13}


def test_a_bare_first_name_lists_first_and_last_name_matches():
    assert resolved("connor") is None
    assert {4, 5, 6} <= candidates("connor")


def test_nothing_matches():
    r = INDEX.resolve("zzzzzz")
    assert r.player is None and r.candidates == ()
    assert INDEX.resolve("   ").candidates == ()


def test_search_ranks_exact_matches_first():
    assert [pl.nhl_id for pl in INDEX.search("hughes", 2)] == [2, 3]  # by name within a score
    assert INDEX.search("quinn")[0].nhl_id == 1
    assert INDEX.search("") == []


def test_only_the_first_max_query_length_characters_count():
    padded = "quinn hughes".ljust(MAX_QUERY_LENGTH)
    assert resolved(padded + "x" * 6000) == 1
    assert INDEX.search(padded + "x" * 6000)[0].nhl_id == 1
    assert INDEX.resolve("4" * 6000).player is None  # too many digits for int(): no error
    assert INDEX.resolve("²").player is None  # a digit int() refuses: no error
    # cut again after normalizing: one character can become several ("㎯" -> "rads2")
    assert len(_query("㎯" * 6000)) == MAX_QUERY_LENGTH


def test_a_huge_query_stays_fast():
    """/contract autocomplete runs on the event loop at every keystroke."""
    names = ("".join(n).title() for n in product(string.ascii_lowercase, repeat=3))
    index = PlayerIndex([p(i, "Connor", f"{n}son") for i, n in enumerate(islice(names, 900))])
    start = time.perf_counter()
    for text in ("x" * 6000, "connor " * 900, "㎯" * 6000):
        index.search(text)
        index.resolve(text)
    assert time.perf_counter() - start < 0.5


def test_label_tells_namesakes_apart():
    assert PLAYERS[11].label == "Elias Pettersson · VAN · C #40"
    assert p(1, "A", "B", "TOR", "", None).label == "A B · TOR"


def test_first_and_last_name_variants():
    assert first_names("Zachary") == ["Zachary", "zac", "zach", "zack"]
    assert "maxwell" in first_names("Max")
    assert first_names("Quinn") == ["Quinn"]
    assert last_names("Silaev") == ["Silaev", "silayev"]
    assert last_names("Silayev") == ["Silayev", "silaev"]
    assert last_names("Hughes") == ["Hughes"]


def test_parse_roster(nhl_fixture):
    players = parse_roster(nhl_fixture("roster_NJD"), "NJD")
    assert len(players) == 27
    jack = next(pl for pl in players if pl.last == "Hughes" and pl.first == "Jack")
    assert (jack.team, jack.position, jack.number) == ("NJD", "C", 86)


def test_parse_roster_skips_bad_entries():
    data = {
        "forwards": [
            {"id": 1},
            {"id": 2, "firstName": {"default": "A"}, "lastName": {"default": "B"}},
        ]
    }
    assert [pl.nhl_id for pl in parse_roster(data, "TOR")] == [2]
    assert parse_roster({}, "TOR") == []


def test_dumps_and_loads_round_trip():
    assert loads(dumps(PLAYERS)) == PLAYERS
    assert loads(None) == [] and loads("not json") == [] and loads('[{"x": 1}]') == []


def test_index_keeps_each_player_once():
    index = PlayerIndex([PLAYERS[0], PLAYERS[0]])
    assert len(index) == 1 and index.get(1) == PLAYERS[0] and index.get(99) is None
