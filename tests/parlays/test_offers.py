from dataclasses import replace
from datetime import UTC, datetime, timedelta

from vezina.odds.cache import Event, Price, Quote
from vezina.parlays.offers import (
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
from vezina.services.choices import CHOICE_NAME_MAX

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
        assert len(key) <= CHOICE_NAME_MAX and parse_key(key) == (A, selection)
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
    assert all(len(name) <= CHOICE_NAME_MAX and len(key) <= CHOICE_NAME_MAX for name, key in found)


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


# ---- player props (vezina-bra) ------------------------------------------------

MATTHEWS, NYLANDER, STOLARZ = 8479318, 8477939, 8476932


def prop(player_id, name, market, outcome, point, odds, game_id=A):
    from vezina.odds.cache import PropPrice, PropQuote

    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    event = Event("the-odds-api", f"ev{game_id}", away, home, START, game_id)
    price = PropPrice(event.event_id, market, player_id, name, outcome, point, odds, "dk")
    return PropQuote(event, price, FETCHED)


def prop_board():
    return [
        prop(MATTHEWS, "Auston Matthews", "points", "over", 1.5, 2050),
        prop(MATTHEWS, "Auston Matthews", "points", "under", 1.5, 1769),
        prop(MATTHEWS, "Auston Matthews", "points", "over", 0.5, 1300),  # an alternate line
        prop(NYLANDER, "William Nylander", "points", "over", 0.5, 1400),
        prop(NYLANDER, "William Nylander", "points", "under", 0.5, 2900),
        prop(MATTHEWS, "Auston Matthews", "anytime_goal", "yes", None, 2200),
        prop(STOLARZ, "Anthony Stolarz", "saves", "over", 26.5, 1909),
        prop(STOLARZ, "Anthony Stolarz", "saves", "under", 26.5, 1909),
    ]


def test_one_prop_offer_per_player_line_and_side():
    from vezina.parlays.offers import prop_offers

    found = prop_offers([*prop_board(), prop_board()[0]])  # a duplicate quote
    assert len(found) == 8
    first = found[0]
    assert (first.game_id, first.start, first.provider, first.event_id) == (
        A,
        START,
        "the-odds-api",
        f"ev{A}",
    )
    assert first.selection == Selection("points", "over", 1.5, MATTHEWS)
    assert first.selection.player == "Auston Matthews"
    listed = prop(MATTHEWS, "Auston Matthews", "points", "over", 2.5, 3000)
    unmatched = replace(listed, event=replace(listed.event, nhl_game_id=None))
    assert prop_offers([unmatched]) == []  # no NHL game: never offered


def test_prop_keys_round_trip_and_refuse_anything_else():
    over = Selection("points", "over", 1.5, MATTHEWS, "Auston Matthews")
    goal = Selection("anytime_goal", "yes", None, MATTHEWS)
    assert offer_key(A, over) == f"{A}:pts:{MATTHEWS}:over:1.5"
    assert offer_key(A, goal) == f"{A}:ags:{MATTHEWS}:yes:"
    for selection in (over, goal, Selection("saves", "under", 25.0, STOLARZ)):
        assert parse_key(offer_key(A, selection)) == (A, selection)
    for bad in (
        f"{A}:pts:{MATTHEWS}:yes:1.5",  # not a side of points
        f"{A}:pts:{MATTHEWS}:over:",  # no line
        f"{A}:pts:{MATTHEWS}:over:1.25",  # not a half
        f"{A}:pts:{MATTHEWS}:over:0",
        f"{A}:ags:{MATTHEWS}:yes:0.5",  # a yes takes no line
        f"{A}:ags:{MATTHEWS}:over:",
        f"{A}:ml:{MATTHEWS}:over:1.5",  # a game market isn't a prop
        f"{A}:pts:McDavid:over:1.5",
        f"{A}:pts:84²:over:1.5",  # a Unicode digit
        f"{A}:pts:TOR:",  # a prop code in a game market's key
    ):
        assert parse_key(bad) is None, bad


def test_props_are_listed_when_named_not_for_a_team():
    from vezina.parlays.offers import prop_offers

    offered = offers(board()) + prop_offers(prop_board())
    keys = [key for _, key in choices(offered, "tor", 25)]
    assert keys and all(":pts:" not in k and ":sv:" not in k for k in keys)
    named = choices(offered, "matthews", 25)
    assert [key for _, key in named] == [
        f"{A}:ags:{MATTHEWS}:yes:",
        f"{A}:pts:{MATTHEWS}:over:0.5",
        f"{A}:pts:{MATTHEWS}:over:1.5",
        f"{A}:pts:{MATTHEWS}:under:1.5",
    ]
    assert named[2][0] == ("BOS @ TOR Sat 7:00 PM ET · Auston Matthews Over 1.5 points +105 (2.05)")
    assert [key for _, key in choices(offered, "maple leafs saves", 25)] == [
        f"{A}:sv:{STOLARZ}:over:26.5",
        f"{A}:sv:{STOLARZ}:under:26.5",
    ]
    assert [key for _, key in choices(offered, "matthews 1.5 under", 25)] == [
        f"{A}:pts:{MATTHEWS}:under:1.5"
    ]
    assert choices(offered, "matthews wild", 25) == []  # not COL @ MIN's
    assert len(choices(offered, "", 25)) == len(offers(board()))  # props need a word
    assert all(len(n) <= CHOICE_NAME_MAX and len(k) <= CHOICE_NAME_MAX for n, k in named)


def test_prop_fields_most_likely_first_within_discords_limits():
    from vezina.parlays.offers import prop_fields, prop_offers

    fields = prop_fields(prop_offers(prop_board()))
    assert fields == [
        ("Anytime goal", "Auston Matthews: Yes +120 (2.20)"),
        (
            "Points",
            "Auston Matthews 0.5: Over -333 (1.30)\n"
            "William Nylander 0.5: Over -250 (1.40) · Under +190 (2.90)\n"
            "Auston Matthews 1.5: Over +105 (2.05) · Under -130 (1.769)",
        ),
        ("Saves", "Anthony Stolarz 26.5: Over -110 (1.909) · Under -110 (1.909)"),
    ]
    many = [prop(n, f"Player Number {n:02d}", "points", "over", 0.5, 1500 + n) for n in range(60)]
    [(_, value)] = prop_fields(prop_offers(many), limit=1024)
    assert len(value) <= 1024 and value.endswith("more: pick a `player`")
    assert value.startswith("Player Number 00 0.5: Over")
