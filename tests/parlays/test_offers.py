from datetime import UTC, datetime, timedelta

from vezina.odds.cache import Event, Price, Quote
from vezina.parlays.offers import (
    CHOICE_MAX,
    choice_name,
    choices,
    find,
    game_lines,
    offer_key,
    offers,
    parse_key,
    start_text,
)
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER, Selection

START = datetime(2026, 12, 27, 0, tzinfo=UTC)  # Sat 7:00 PM ET
FETCHED = START - timedelta(hours=2)
A, B = 2026020500, 2026020501


def quote(game_id, market, outcome, point, odds, book="draftkings", start=START):
    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    event = Event("nhl", str(game_id), away, home, start, game_id)
    return Quote(event, Price(event.event_id, market, outcome, point, odds, book), FETCHED)


def board():
    return [
        quote(A, MONEYLINE, "BOS", None, 2300),
        quote(A, MONEYLINE, "TOR", None, 1666),
        quote(A, MONEYLINE, "TOR", None, 1700, book="fanduel"),  # a second book: not offered
        quote(A, PUCKLINE, "BOS", 1.5, 1500),
        quote(A, PUCKLINE, "TOR", -1.5, 2700),
        quote(A, TOTAL, OVER, 6.5, 1909),
        quote(A, TOTAL, UNDER, 6.5, 1909),
        quote(B, MONEYLINE, "COL", None, 1800, start=START + timedelta(hours=1)),
        quote(B, MONEYLINE, "MIN", None, 2050, start=START + timedelta(hours=1)),
    ]


def test_one_offer_per_game_market_and_side():
    offered = offers(board())
    assert len(offered) == 8
    tor = find(offered, A, Selection(MONEYLINE, "TOR"))
    assert tor is not None and (tor.odds_milli, tor.bookmaker) == (1666, "draftkings")
    assert tor.priced_at == FETCHED  # when the cache fetched it: its freshness
    leg = tor.leg(START - timedelta(minutes=5))  # the NHL's start
    assert (leg.start, leg.odds_milli, leg.provider, leg.event_id) == (
        START - timedelta(minutes=5),
        1666,
        "nhl",
        str(A),
    )


def test_keys_round_trip_and_refuse_anything_else():
    for selection in (
        Selection(MONEYLINE, "TOR"),
        Selection(PUCKLINE, "TOR", -1.5),
        Selection(TOTAL, OVER, 6.5),
    ):
        key = offer_key(A, selection)
        assert len(key) <= CHOICE_MAX and parse_key(key) == (A, selection)
    assert offer_key(A, Selection(MONEYLINE, "TOR")) == f"{A}:ml:TOR:"
    for text in (
        "TOR",
        "",
        f"{A}:ml:TOR:1.5",  # a moneyline has no line
        f"{A}:tot:TOR:6.5",  # a total's sides are over/under
        f"{A}:pl:TOR:",
        f"{A}:pl:TOR:nan",
        f"{A}:xx:TOR:",
        "abc:ml:TOR:",
        f"{A}:ml::",
        "1:" * 60,
        # forged option values: Unicode digits pass isdigit() but not int()
        "²:ml:TOR:",
        f"{A}²:pl:TOR:-1.5",
        "\u0663:ml:TOR:",  # an Arabic-Indic 3
        f"-{A}:ml:TOR:",
        f"{A}:pl:TOR:²",
        f"{A}:pl:TOR:inf",
        f"{A}:pl:TOR:1e999",
        f"{A}:tot:Over:-inf",
        f"{A}:pl:TOR:1:5",
    ):
        assert parse_key(text) is None, text


def test_find_needs_the_same_line():
    offered = offers(board())
    assert find(offered, A, Selection(PUCKLINE, "TOR", -1.5)) is not None
    assert find(offered, A, Selection(PUCKLINE, "TOR", -2.5)) is None  # the line moved
    assert find(offered, B, Selection(TOTAL, OVER, 6.5)) is None


def test_choices_filter_by_what_is_typed_within_discords_limits():
    offered = offers(board())
    names = [name for name, _ in choices(offered, "", 25)]
    assert names[0] == "BOS @ TOR Sat 7:00 PM ET · BOS moneyline +130 (2.30)"
    assert len(names) == 8
    assert [k for _, k in choices(offered, "wild", 25)] == [f"{B}:ml:COL:", f"{B}:ml:MIN:"]
    assert [k for _, k in choices(offered, "tor puck", 25)] == [
        f"{A}:pl:BOS:1.5",
        f"{A}:pl:TOR:-1.5",
    ]
    assert len(choices(offered, "over", 25)) == 1
    assert len(choices(offered, "", 3)) == 3
    many = offers([quote(A + n, MONEYLINE, "BOS", None, 2300) for n in range(40)])
    found = choices(many, "bos", 25)
    assert len(found) == 25
    assert all(len(name) <= CHOICE_MAX and len(key) <= CHOICE_MAX for name, key in found)


def test_start_text_is_eastern_time():
    assert start_text(START) == "Sat 7:00 PM ET"
    assert choice_name(offers(board())[0]).startswith("BOS @ TOR Sat 7:00 PM ET")


def test_game_lines():
    lines = game_lines([o for o in offers(board()) if o.game_id == A])
    assert lines == [
        "Moneyline: BOS +130 (2.30) · TOR -150 (1.666)",
        "Puck line: BOS +1.5 -200 (1.50) · TOR -1.5 +170 (2.70)",
        "Total: Over 6.5 -110 (1.909) · Under 6.5 -110 (1.909)",
    ]
