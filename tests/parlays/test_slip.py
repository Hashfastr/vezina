from dataclasses import replace
from datetime import UTC, datetime, timedelta

from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.parlays.draft import Draft
from vezina.parlays.offers import Offer, find, offer_key, offers, prop_offers
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER, Selection, Slip
from vezina.parlays.slip import (
    ADDING,
    BET,
    BRANCH,
    GAME,
    GONE_FROM_MENU,
    KIND,
    MARKET,
    MENU_MAX,
    NO_GAMES,
    PARLAY,
    PLAYER,
    REMOVING,
    SAME_GAME,
    SIDE,
    SLIP,
    STAKE_MAX,
    TEAM,
    BetSlip,
    bet_options,
    game_options,
    key_title,
    kind_options,
    leg_title,
    market_options,
    parse_stake,
    player_bets,
    player_options,
    player_shares,
    share_options,
    side_options,
)
from vezina.parlays.tree import GONE_OFF_OFFER, GONE_STARTED, PROPS, locked
from vezina.parlays.view import pick_text

START = datetime(2026, 12, 27, 0, tzinfo=UTC)  # Sat 7:00 PM ET
FETCHED = START - timedelta(hours=2)
A, B = 2026020500, 2026020501  # BOS @ TOR at 7, COL @ MIN at 8
MATTHEWS, NYLANDER, STOLARZ, PASTRNAK = 8479318, 8477939, 8476932, 8477956
TEAMS = {MATTHEWS: "TOR", NYLANDER: "TOR", STOLARZ: "TOR", PASTRNAK: "BOS"}


def quote(game_id, market, outcome, point, odds):
    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    start = START if game_id == A else START + timedelta(hours=1)
    event = Event("nhl", str(game_id), away, home, start, game_id)
    return Quote(event, Price(event.event_id, market, outcome, point, odds, "dk"), FETCHED)


def board() -> list[Offer]:
    return offers(
        [
            quote(A, MONEYLINE, "BOS", None, 2300),
            quote(A, MONEYLINE, "TOR", None, 1666),
            quote(A, PUCKLINE, "BOS", 1.5, 1500),
            quote(A, PUCKLINE, "TOR", -1.5, 2700),
            quote(A, TOTAL, OVER, 6.5, 1909),
            quote(A, TOTAL, UNDER, 6.5, 1909),
            quote(B, MONEYLINE, "COL", None, 1800),
            quote(B, MONEYLINE, "MIN", None, 2050),
        ]
    )


def prop(player_id, name, market, outcome, point, odds) -> PropQuote:
    event = Event("the-odds-api", "ev-a", "BOS", "TOR", START, A)
    price = PropPrice("ev-a", market, player_id, name, outcome, point, odds, "dk")
    return PropQuote(event, price, FETCHED)


def props() -> list[Offer]:
    return prop_offers(
        [
            prop(MATTHEWS, "Auston Matthews", "points", "over", 1.5, 2050),
            prop(MATTHEWS, "Auston Matthews", "points", "under", 1.5, 1769),
            prop(MATTHEWS, "Auston Matthews", "points", "over", 0.5, 1300),
            prop(MATTHEWS, "Auston Matthews", "anytime_goal", "yes", None, 2200),
            prop(NYLANDER, "William Nylander", "points", "over", 0.5, 1400),
            prop(STOLARZ, "Anthony Stolarz", "saves", "over", 26.5, 1909),
            prop(PASTRNAK, "David Pastrnak", "anytime_goal", "yes", None, 2400),
        ]
    )


def key(game_id: int, selection: Selection) -> str:
    return offer_key(game_id, selection)


TOR_ML = key(A, Selection(MONEYLINE, "TOR"))
COL_ML = key(B, Selection(MONEYLINE, "COL"))


def slip(*legs: str, props_offered: bool = False, max_legs: int = 10) -> BetSlip:
    """A slip over board(), with `legs` (offer keys) on it."""
    state = BetSlip(max_legs, props_offered, board())
    for leg in legs:
        state.start_adding()
        if state.step() == BRANCH:  # another game: a parlay
            assert state.choose(PARLAY)
        game_id = leg.split(":")[0]
        market = {"ml": MONEYLINE, "pl": PUCKLINE, "tot": TOTAL}[leg.split(":")[1]]
        assert state.choose(game_id) and state.choose(market) and state.choose(leg)
    state.notes.clear()
    return state


# ---- the menus ----------------------------------------------------------------


def test_the_game_menu_lists_games_with_odds_earliest_first_but_not_taken_ones():
    options = game_options(board(), taken=set())
    assert [(o.label, o.value) for o in options] == [
        ("BOS @ TOR · Sat 7:00 PM ET", str(A)),
        ("COL @ MIN · Sat 8:00 PM ET", str(B)),
    ]
    assert options[0].description == "Boston Bruins at Toronto Maple Leafs"
    assert [o.value for o in game_options(board(), taken={A})] == [str(B)]  # one leg per game
    tor = quote(A, MONEYLINE, "TOR", None, 1666)

    def game(n: int) -> Quote:  # game A + n, starting n minutes after A
        start = START + timedelta(minutes=n)
        return replace(tor, event=replace(tor.event, nhl_game_id=A + n, commence_time=start))

    many = offers(game(n) for n in range(30, 0, -1))  # 30 games, the latest first
    listed = game_options(many, taken=set())
    assert len(listed) == MENU_MAX and listed[0].value == str(A + 1)  # the earliest first


def test_bet_types_are_the_games_markets_then_player_bets_when_offered():
    assert [(o.label, o.value) for o in kind_options(board(), A, props=False)] == [
        ("Winner", MONEYLINE),
        ("Puck line", PUCKLINE),
        ("Total goals", TOTAL),
    ]
    assert [o.label for o in kind_options(board(), B, props=True)] == ["Winner", "Player bets"]


def test_sides_show_their_odds_as_the_autocomplete_does():
    def labels(market):
        return [(o.label, o.value) for o in side_options(board(), A, market)]

    assert labels(MONEYLINE) == [
        ("BOS moneyline +130 (2.30)", key(A, Selection(MONEYLINE, "BOS"))),
        ("TOR moneyline -150 (1.666)", TOR_ML),
    ]
    assert [label for label, _ in labels(PUCKLINE)] == [
        "BOS +1.5 puck line -200 (1.50)",
        "TOR -1.5 puck line +170 (2.70)",
    ]
    assert [label for label, _ in labels(TOTAL)] == [
        "Over 6.5 -110 (1.909)",
        "Under 6.5 -110 (1.909)",
    ]


def test_player_bets_go_team_then_player_then_bet():
    shares = player_shares(props(), TEAMS)
    assert [(s.label, s.player_ids) for s in shares] == [
        ("BOS: Boston Bruins", (PASTRNAK,)),  # the away team first
        ("TOR: Toronto Maple Leafs", (MATTHEWS, NYLANDER, STOLARZ)),  # by surname
    ]
    assert [o.description for o in share_options(shares)] == [
        "1 player with bets",
        "3 players with bets",
    ]
    players = player_options(props(), shares[1])
    assert [(o.label, o.description) for o in players] == [
        ("Auston Matthews", "Anytime goal · Points"),
        ("William Nylander", "Points"),
        ("Anthony Stolarz", "Saves"),
    ]
    bets = bet_options(player_bets(props(), MATTHEWS))
    assert [o.label for o in bets] == [
        "To score +120 (2.20)",
        "Over 0.5 points -333 (1.30)",
        "Over 1.5 points +105 (2.05)",
        "Under 1.5 points -130 (1.769)",
    ]
    assert bets[2].value == f"{A}:pts:{MATTHEWS}:over:1.5"


def test_players_the_rosters_dont_place_are_listed_together():
    assert [s.label for s in player_shares(props(), {})] == ["Every player"]
    some = {MATTHEWS: "TOR"}
    assert [s.label for s in player_shares(props(), some)] == [
        "TOR: Toronto Maple Leafs",
        "Other players",
    ]


def test_a_team_too_big_for_a_menu_is_cut_by_surname():
    many = prop_offers(
        prop(9000 + n, f"Skater {chr(ord('A') + n % 26)}{n:02d}", "points", "over", 0.5, 1500)
        for n in range(30)
    )
    shares = player_shares(many, {9000 + n: "TOR" for n in range(30)})
    assert [len(s.player_ids) for s in shares] == [MENU_MAX, 5]
    assert shares[0].label == "TOR: Toronto Maple Leafs (A-U)"
    assert shares[1].label == "TOR: Toronto Maple Leafs (V-Z)"
    assert len({s.key for s in shares}) == 2


def test_a_player_with_more_bets_than_a_menu_holds_gets_a_market_menu():
    shots = [
        prop(MATTHEWS, "Auston Matthews", "shots", side, n + 0.5, 1900)
        for n in range(1, 15)
        for side in ("over", "under")
    ]
    found = prop_offers([*shots, prop(MATTHEWS, "Auston Matthews", "points", "over", 0.5, 1300)])
    state = BetSlip(10, True, board())
    state.start_adding()
    assert state.choose(str(A)) and state.choose(PROPS)
    state.load_props(A, found, {MATTHEWS: "TOR"}, None)  # as the cog fetched them
    assert state.choose("TOR:0") and state.choose(str(MATTHEWS))
    assert state.step() == MARKET
    assert [(o.label, o.description) for o in state.options()] == [
        ("Points", "1 bet"),
        ("Shots on goal", "28 bets"),
    ]
    assert state.choose("shots") and state.step() == BET
    menu = state.options()
    assert len(menu) == MENU_MAX and menu[0].label == "Over 1.5 shots on goal -111 (1.90)"
    state.back()
    assert state.step() == MARKET
    assert market_options(player_bets(found, MATTHEWS, "points")) == [state.options()[0]]


# ---- the slip -----------------------------------------------------------------


def test_a_leg_is_a_game_then_a_bet_type_then_a_side():
    state = BetSlip(10, False, board())
    state.start_adding()
    assert (state.mode, state.step(), state.placeholder()) == (ADDING, GAME, "Pick a game")
    assert state.adding_text() == ""
    assert state.choose(str(A)) and state.step() == KIND
    assert state.adding_text() == "BOS @ TOR · Sat 7:00 PM ET"
    assert state.choose(MONEYLINE) and state.step() == SIDE
    assert state.adding_text() == "BOS @ TOR · Sat 7:00 PM ET \N{RIGHTWARDS ARROW} Winner"
    state.back()
    assert state.step() == KIND
    assert state.choose(MONEYLINE) and state.choose(TOR_ML)
    assert (state.mode, state.adding_text()) == (SLIP, None)
    assert state.notes == ["Added: BOS @ TOR: TOR moneyline -150 (1.666)."]
    assert state.leg_lines() == ["1. BOS @ TOR · Sat 7:00 PM ET: **TOR moneyline** -150 (1.666)"]
    assert state.picks() == [(A, Selection(MONEYLINE, "TOR"))]
    state.start_adding()
    assert [o.value for o in state.options()] == [str(B)]  # one leg per game
    assert not state.choose(str(A)) and state.notes[-1] == GONE_FROM_MENU
    state.back()
    assert state.mode == SLIP


def test_the_slip_shows_combined_odds_and_the_payout_once_a_stake_is_entered():
    state = slip(TOR_ML, COL_ML)
    assert state.odds() == 2998  # 1.666 x 1.80
    assert state.payout(max_payout=0) is None
    state.stake = 10
    assert state.payout(max_payout=0) == 29
    assert state.payout(max_payout=20) == 20
    assert state.stake_hint(120, 0) == "You have 120 points. A win pays 2.998 times the stake."
    assert state.stake_hint(120, 50).startswith("You have 120 points, at most 50 a bet.")


def test_legs_come_off_one_at_a_time_or_all_at_once():
    state = slip(TOR_ML, COL_ML)
    state.start_removing()
    assert (state.mode, state.placeholder()) == (REMOVING, "Take which leg off?")
    assert [(o.label, o.value) for o in state.options()] == [
        ("1. BOS @ TOR: TOR moneyline", "0"),
        ("2. COL @ MIN: COL moneyline", "1"),
    ]
    assert state.choose("0") and state.mode == SLIP
    assert state.notes == ["Taken off: BOS @ TOR: TOR moneyline."]
    assert state.picks() == [(B, Selection(MONEYLINE, "COL"))]
    state.clear()
    assert state.legs == [] and state.notes[-1] == "Your slip is empty."
    state.start_removing()
    assert state.mode == SLIP  # nothing to take off


def test_a_game_the_nhl_has_started_comes_off_before_the_odds_start():
    state = slip(TOR_ML)
    state.start_adding()
    state.choose(str(B))
    state.prune(START - timedelta(hours=1), nhl_started={B})  # the NHL lists COL @ MIN live
    assert [leg.game_id for leg in state.legs] == [A]
    assert {o.game_id for o in state.offered} == {A} and state.path.game_id is None
    assert state.notes == ["That game has started: pick another."]
    state.prune(START - timedelta(hours=1), nhl_started={A})
    assert state.legs == [] and state.offered == []
    assert state.notes[-1] == "BOS @ TOR: TOR moneyline is off your slip: its game has started."


def test_a_full_slip_opens_no_game_menu():
    state = slip(TOR_ML, COL_ML, max_legs=2)
    state.start_adding()
    assert state.mode == SLIP and state.notes == ["A slip can have at most 2 legs."]


def test_a_game_that_starts_comes_off_the_slip_and_the_menus():
    state = slip(TOR_ML)
    state.start_adding()
    state.choose(str(B))
    state.prune(START - timedelta(minutes=1))
    assert len(state.legs) == 1 and state.notes == []
    state.prune(START + timedelta(hours=1))  # both games started
    assert state.legs == [] and state.path.game_id is None
    assert state.notes == [
        "BOS @ TOR: TOR moneyline is off your slip: its game has started.",
        "That game has started: pick another.",
    ]
    state.tidy()  # nothing left to bet on
    assert state.mode == SLIP and NO_GAMES in state.notes


def test_a_menu_left_empty_backs_out():
    state = BetSlip(10, False, board())
    state.start_adding()
    state.choose(str(A))
    state.choose(TOTAL)
    state.offered = [o for o in state.offered if o.selection.market != TOTAL]  # gone meanwhile
    state.tidy()
    assert (state.step(), state.notes) == (KIND, [GONE_FROM_MENU])


def test_placing_takes_back_gone_legs_and_moved_prices():
    state = slip(TOR_ML, COL_ML)
    state.drop({0: "its game has started (bets close at puck drop)."})
    assert state.notes == [
        "BOS @ TOR: TOR moneyline is off your slip: its game has started (bets close at puck drop)."
    ]
    assert state.picks() == [(B, Selection(MONEYLINE, "COL"))]
    offer = find(board(), B, Selection(MONEYLINE, "COL"))
    assert offer is not None
    moved = replace(offer.leg(START), odds_milli=1700, bookmaker="fd", priced_at=START)
    assert locked(state.legs) != locked([moved])
    state.reprice(Slip((moved,), 10))
    assert locked(state.legs) == locked([moved])
    assert (state.legs[0].bookmaker, state.legs[0].start) == ("fd", offer.start)


def test_player_bets_fetch_the_games_props_each_time_they_are_picked():
    state = BetSlip(10, True, board())
    state.start_adding()
    state.choose(str(A))
    assert state.choose(PROPS) and state.needs_props() == A
    assert state.step() == KIND  # until they're in
    state.load_props(A, [], {}, "Player props open 8 hours before puck drop.")
    assert state.notes == ["Player props open 8 hours before puck drop."]
    assert (state.step(), state.needs_props()) == (KIND, None)
    state.choose(PROPS)
    state.load_props(A, props(), TEAMS, None)
    assert state.step() == TEAM and state.needs_props() is None
    assert [o.label for o in state.options()] == ["BOS: Boston Bruins", "TOR: Toronto Maple Leafs"]
    state.back()
    assert state.step() == KIND and A in state.props
    state.choose(PROPS)
    assert state.needs_props() == A  # each Player bets pick reads them again: they move
    state.load_props(A, props(), TEAMS, None)
    assert state.choose("TOR:0") and state.step() == PLAYER
    assert state.choose(str(MATTHEWS)) and state.step() == BET
    arrow = " \N{RIGHTWARDS ARROW} "
    assert state.adding_text() == arrow.join(
        ["BOS @ TOR · Sat 7:00 PM ET", "Player bets", "TOR: Toronto Maple Leafs", "Auston Matthews"]
    )
    assert state.choose(f"{A}:pts:{MATTHEWS}:over:1.5") and state.mode == SLIP
    assert state.notes[-1] == "Added: BOS @ TOR: Auston Matthews Over 1.5 points +105 (2.05)."
    assert state.picks() == [(A, Selection("points", "over", 1.5, MATTHEWS))]


def test_stakes_are_whole_points():
    typed = {"25": 25, " 1,000 ": 1000, "1 000": 1000, str(STAKE_MAX): STAKE_MAX}
    for text, stake in typed.items():
        assert parse_stake(text) == stake, text
    for text in ("0", "-5", "2.5", "abc", "", "²", "1e3", str(STAKE_MAX + 1)):
        assert parse_stake(text) is None, text


# ---- the kind follows from the legs (vezina-l09); same game parlays (vezina-nna)


def same_game_slip(*legs: str) -> BetSlip:
    """A slip with player bets offered, priced at [parlays] same_game_factor
    0.85, with `legs` (offer keys of game markets) on it."""
    state = slip(*legs, props_offered=True)
    state.same_game_factor_milli = 850
    return state


def add_matthews(state: BetSlip, key: str = f"{A}:pts:{MATTHEWS}:over:1.5") -> None:
    """Adding a leg at BOS @ TOR's bet types: Player bets -> TOR -> Matthews -> `key`."""
    assert state.choose(PROPS)
    add_player_bet(state, key)


def add_player_bet(state: BetSlip, key: str = f"{A}:pts:{MATTHEWS}:over:1.5") -> None:
    """Adding a player bet on BOS @ TOR once its props are wanted (the bet
    type Player bets, or Add player bet): TOR -> Matthews -> `key`."""
    assert state.needs_props() == A
    state.load_props(A, props(), TEAMS, None)
    assert state.choose("TOR:0") and state.choose(str(MATTHEWS)) and state.choose(key)


def test_an_empty_slip_starts_with_a_game_and_one_leg_is_a_game_or_player_bet():
    state = same_game_slip()
    state.start_adding()
    assert (state.step(), state.placeholder(), state.at_first_menu()) == (GAME, "Pick a game", True)
    assert [o.label for o in kind_options(board(), A, props=True)][-1] == "Player bets"
    assert state.choose(str(A)) and state.choose(MONEYLINE) and state.choose(TOR_ML)
    assert (state.kind(), state.same_game_id(), state.same_game_factor()) == (
        "Game bet",
        None,
        None,
    )
    alone = same_game_slip()
    alone.start_adding()
    assert alone.choose(str(A))
    add_matthews(alone)  # a lone player bet still works
    assert (alone.kind(), alone.odds()) == ("Player bet", 2050)
    nothing = BetSlip(10, True, [])
    nothing.start_adding()
    nothing.tidy()
    assert nothing.mode == SLIP and nothing.notes == [NO_GAMES]


def test_a_one_leg_slip_adds_another_game_or_player_bets_on_its_game():
    """vezina-8qh, as the bet page: the Bet type menu, Add another game (game
    -> bet type -> side) or Add player bet (straight to team -> player ->
    bet on the slip's game: no bet type menu, and no game bet on it)."""
    state = same_game_slip(TOR_ML)
    state.start_adding()
    assert (state.step(), state.at_first_menu()) == (BRANCH, True)
    assert state.placeholder() == "Bet type"
    assert [(o.label, o.value, o.description) for o in state.options()] == [
        ("Add another game", PARLAY, None),
        ("Add player bet", SAME_GAME, "Same-game parlay adds 0.85 multiplier"),
    ]
    state.same_game_factor_milli = 900  # the configured factor, as the page writes it
    assert state.options()[1].description == "Same-game parlay adds 0.90 multiplier"
    arrow = " \N{RIGHTWARDS ARROW} "
    assert state.choose(PARLAY) and state.step() == GAME and not state.at_first_menu()
    assert state.adding_text() == "Parlay"
    assert [o.value for o in state.options()] == [str(B)]  # one leg per game
    assert state.choose(str(B)) and state.step() == KIND  # another game keeps its bet types
    assert [o.label for o in state.options()] == ["Winner", "Player bets"]
    state.back()
    state.back()
    assert state.step() == BRANCH
    state.props[A] = props()  # fetched before: Add player bet reads them again
    assert state.choose(SAME_GAME) and state.needs_props() == A
    assert (state.path.game_id, state.path.kind) == (A, PROPS)
    state.load_props(A, props(), TEAMS, None)
    assert (state.step(), state.placeholder()) == (TEAM, "Pick a team")
    assert not state.at_first_menu()
    assert state.adding_text() == arrow.join(
        ["Same game parlay", "BOS @ TOR · Sat 7:00 PM ET", "Player bets"]
    )
    state.back()  # no bet type menu to go back to: the Bet type menu
    assert state.step() == BRANCH
    state.back()
    assert state.mode == SLIP
    plain = slip(TOR_ML)  # no player bets: only another game, no BRANCH menu
    plain.start_adding()
    assert (plain.step(), plain.at_first_menu()) == (GAME, True)
    plain.back()
    assert plain.mode == SLIP
    last = same_game_slip(COL_ML)  # no other game: straight to player bets on its game
    last.offered = [o for o in last.offered if o.game_id == B]
    last.start_adding()
    assert (last.needs_props(), last.path.kind) == (B, PROPS)
    last.load_props(B, [], {}, "No player props.")  # none: back to the slip, saying why
    assert last.mode == SLIP and last.notes == ["No player props."]


def test_add_player_bet_on_a_one_leg_slip_finds_no_props():
    """The props refused: the note, then the Bet type menu again."""
    state = same_game_slip(TOR_ML)
    state.start_adding()
    assert state.choose(SAME_GAME)
    state.load_props(A, [], {}, "Player props open 8 hours before puck drop.")
    assert state.notes == ["Player props open 8 hours before puck drop."]
    assert (state.step(), state.needs_props()) == (BRANCH, None)
    assert state.choose(SAME_GAME)
    add_player_bet(state)
    assert (state.kind(), state.same_game_id(), state.mode) == ("Same game parlay", A, SLIP)


def test_a_same_game_parlay_stays_on_its_game_and_lists_only_what_its_legs_leave():
    state = same_game_slip(TOR_ML)
    state.start_adding()
    assert state.choose(SAME_GAME)
    add_player_bet(state)
    assert (state.kind(), state.same_game_id(), state.same_game_factor()) == (
        "Same game parlay",
        A,
        850,
    )
    assert state.odds() == 2903
    state.stake = 100
    assert state.payout(max_payout=0) == 290  # 100 x 1.666 x 2.05 x 0.85
    assert state.stake_hint(120, 0) == "You have 120 points. A win pays 2.903 times the stake."
    state.start_adding()  # its game is its legs': straight to its player bets, no other game
    assert (state.needs_props(), state.path.kind, state.path.same_game) == (A, PROPS, None)
    state.load_props(A, props(), TEAMS, None)
    assert (state.step(), state.at_first_menu()) == (TEAM, True)
    state.choose("TOR:0")
    assert [o.label for o in state.options()] == ["William Nylander", "Anthony Stolarz"]
    state.add_leg(COL_ML, None)  # another game's: never on its menus
    assert state.notes[-1] == GONE_FROM_MENU and len(state.legs) == 2
    short = replace(state, legs=[replace(leg, odds_milli=1080) for leg in state.legs])
    assert short.stake_hint(120, 0) == (  # 1.08 x 1.08 x 0.85 = 0.991
        "You have 120 points. Trimmed, these odds are too short to place."
    )
    state.back()
    assert state.step() == TEAM
    state.back()  # its first menu: back to the slip
    assert state.mode == SLIP
    state.start_adding()
    state.load_props(A, [], {}, None)  # none: back to the slip
    assert state.mode == SLIP and state.notes[-1] == "No player bets on this game right now."


def test_a_same_game_parlay_with_no_player_left_says_so_as_the_page_does():
    state = same_game_slip(TOR_ML)
    state.start_adding()
    assert state.choose(SAME_GAME)
    add_player_bet(state)
    state.start_adding()
    matthews_only = [o for o in props() if o.selection.player_id == MATTHEWS]
    state.load_props(A, matthews_only, TEAMS, None)  # he has his leg: no team to list
    state.tidy()
    assert state.mode == SLIP and state.notes[-1] == "No other bet on this game fits your slip."


def test_a_parlay_adds_only_games_it_has_no_leg_on():
    state = same_game_slip(TOR_ML, COL_ML)
    assert (state.kind(), state.same_game_id(), state.same_game_factor()) == (
        "2-leg parlay",
        None,
        None,
    )
    state.start_adding()
    assert (state.step(), state.options()) == (GAME, [])  # both games have a leg
    state.tidy()
    assert state.mode == SLIP and NO_GAMES in state.notes
    prop = find(props(), A, Selection("points", "over", 1.5, MATTHEWS))
    assert prop is not None and not state.fits(prop)


def test_taking_legs_off_back_to_one_opens_both_branches():
    sgp = same_game_slip(TOR_ML)
    sgp.start_adding()
    sgp.choose(SAME_GAME)
    add_player_bet(sgp)
    parlay = same_game_slip(TOR_ML, COL_ML)
    for state in (sgp, parlay):
        state.start_removing()
        assert state.choose("1")
        state.start_adding()
        assert state.step() == BRANCH and [o.value for o in state.options()] == [PARLAY, SAME_GAME]
        assert state.kind() == "Game bet"


def test_a_same_game_parlay_never_backs_two_players_to_score_the_first_goal():
    first = prop_offers(
        [
            prop(MATTHEWS, "Auston Matthews", "first_goal", "yes", None, 7000),
            prop(MATTHEWS, "Auston Matthews", "first_goal", "no", None, 1100),
            prop(PASTRNAK, "David Pastrnak", "first_goal", "yes", None, 8000),
            prop(PASTRNAK, "David Pastrnak", "first_goal", "no", None, 1080),
        ]
    )
    state = same_game_slip()
    state.start_adding()
    for value in (str(A), PROPS):
        assert state.choose(value)
    state.load_props(A, first, TEAMS, None)
    assert state.choose("TOR:0") and state.choose(str(MATTHEWS))
    assert state.choose(f"{A}:fgs:{MATTHEWS}:yes:") and state.kind() == "Player bet"
    state.start_adding()
    assert state.choose(SAME_GAME) and state.needs_props() == A
    state.load_props(A, first, TEAMS, None)
    assert [o.label for o in state.options()] == ["BOS: Boston Bruins"]  # Matthews has his bet
    assert state.choose("BOS:0") and state.choose(str(PASTRNAK))
    assert [o.label for o in state.options()] == ["Not to score the first goal -1250 (1.08)"]


def test_a_game_that_starts_while_adding():
    """Another game picked stays picked (its game menu); more bets on the
    slip's game lose that game's leg too: an empty slip's game menu."""
    later = same_game_slip(COL_ML)  # COL @ MIN starts an hour after BOS @ TOR
    later.start_adding()
    assert later.choose(PARLAY) and later.choose(str(A))
    later.prune(START)  # BOS @ TOR drops the puck
    assert later.notes == ["That game has started: pick another."]
    assert (later.step(), later.path.same_game, len(later.legs)) == (GAME, False, 1)
    later.tidy()  # no other game left
    assert later.mode == SLIP and NO_GAMES in later.notes
    state = same_game_slip(TOR_ML)
    state.start_adding()
    assert state.choose(SAME_GAME)
    state.prune(START)
    assert state.legs == [] and (state.step(), state.path.same_game) == (GAME, None)
    assert [o.value for o in state.options()] == [str(B)]


def test_a_parlay_cut_to_one_leg_while_adding_keeps_adding_another_game():
    """BOS @ TOR dropping the puck takes a parlay down to one leg mid-add: it
    stays on another game (no BRANCH menu, the pick still counts, Back works)."""
    c = 2026020502  # NYR @ NJD at 9
    event = Event("nhl", str(c), "NYR", "NJD", START + timedelta(hours=2), c)
    third = offers(
        [Quote(event, Price(event.event_id, MONEYLINE, "NYR", None, 1900, "dk"), FETCHED)]
    )
    picking = same_game_slip(TOR_ML, COL_ML)
    picking.offered += third
    picking.start_adding()
    assert picking.step() == GAME
    picking.prune(START)
    assert (picking.step(), picking.path.same_game, len(picking.legs)) == (GAME, False, 1)
    assert not picking.at_first_menu()  # Back goes to the BRANCH menu
    nyr = key(c, Selection(MONEYLINE, "NYR"))
    assert picking.choose(str(c)) and picking.choose(MONEYLINE) and picking.choose(nyr)
    assert picking.kind() == "2-leg parlay" and GONE_FROM_MENU not in picking.notes
    deeper = same_game_slip(TOR_ML, COL_ML)
    deeper.offered += third
    deeper.start_adding()
    assert deeper.choose(str(c)) and deeper.step() == KIND
    deeper.prune(START)
    assert (deeper.step(), deeper.path.game_id, deeper.at_first_menu()) == (KIND, c, False)
    deeper.back()
    assert (deeper.step(), deeper.path.same_game) == (GAME, False)
    deeper.back()
    assert deeper.step() == BRANCH


# ---- the link's draft (vezina-ojs.8) ---------------------------------------------


def test_a_draft_with_the_same_legs_gives_its_stake_and_keeps_the_menu():
    state = slip(TOR_ML)
    state.start_adding()
    assert state.load_draft(Draft((TOR_ML,), 25, True), FETCHED) is None
    assert (state.stake, state.public, state.mode) == (25, True, ADDING)
    assert state.notes == []


def test_a_draft_with_other_legs_rebuilds_the_slip_and_closes_the_menu():
    state = slip(TOR_ML)
    state.start_adding()
    tor_line = key(A, Selection(PUCKLINE, "TOR", -1.5))
    gone = key(B, Selection(PUCKLINE, "MIN", -1.5))  # not on offer
    assert state.load_draft(Draft((COL_ML, gone, tor_line), 5), FETCHED) == {1: GONE_OFF_OFFER}
    assert state.mode == SLIP and state.draft() == Draft((COL_ML, tor_line), 5)
    assert [leg.odds_milli for leg in state.legs] == [1800, 2700]  # as on offer
    # named by its key's pick, as the bet page names it (api.leg_json), not "Leg 2"
    assert state.notes == [f"MIN -1.5 puck line is off your slip: {GONE_OFF_OFFER}"]


def test_a_leg_known_only_by_its_key_is_named_by_its_pick_else_by_its_number():
    assert key_title(TOR_ML, 0) == "TOR moneyline"
    assert key_title("not a key", 2) == "Leg 3"


def test_a_draft_leg_gone_from_the_offer_is_named_as_the_slip_had_it():
    state = slip(TOR_ML, COL_ML)
    [tor] = [leg for leg in state.legs if leg.game_id == A]
    state.offered = [o for o in state.offered if o.game_id != A]
    assert state.load_draft(Draft((COL_ML, TOR_ML)), FETCHED) == {1: GONE_OFF_OFFER}
    assert state.draft() == Draft((COL_ML,))
    assert state.notes == [f"{leg_title(tor)} is off your slip: {GONE_OFF_OFFER}"]


def test_a_draft_leg_whose_game_started_comes_off():
    state = slip()
    # A starts at START, B later
    assert state.load_draft(Draft((TOR_ML, COL_ML)), START) == {0: GONE_STARTED}
    assert state.draft() == Draft((COL_ML,))
    assert state.notes == [
        f"BOS @ TOR: {pick_text(Selection(MONEYLINE, 'TOR'))} is off your slip: {GONE_STARTED}"
    ]
