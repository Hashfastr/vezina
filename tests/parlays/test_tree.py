from datetime import UTC, datetime, timedelta

from vezina.parlays.draft import Draft
from vezina.parlays.offers import Offer, offer_key
from vezina.parlays.rules import (
    ANYTIME_GOAL,
    MONEYLINE,
    OVER,
    POINTS,
    TOTAL,
    YES,
    Selection,
    payout,
    repeat_error,
    same_game_clash,
)
from vezina.parlays.slip import BetSlip
from vezina.parlays.tree import (
    GONE_OFF_OFFER,
    GONE_STARTED,
    PROPS,
    LegPrice,
    adds,
    bet_types,
    draft_legs,
    fits,
    kept,
    kind,
    leg_games,
    leg_offers,
    price,
    price_draft,
    same_game_factor,
    same_game_id,
)

START = datetime(2026, 12, 27, 0, tzinfo=UTC)
NOW = START - timedelta(hours=1)
FETCHED = START - timedelta(hours=2)
A, B = 2026020500, 2026020501  # BOS @ TOR at 7, COL @ MIN at 8
MATTHEWS, PASTRNAK = 8479318, 8477956
FACTOR = 850


def offer(game_id: int, selection: Selection, odds: int, priced=FETCHED) -> Offer:
    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    start = START if game_id == A else START + timedelta(hours=1)
    return Offer(game_id, away, home, start, selection, odds, "dk", priced, "nhl", str(game_id))


TOR_ML = offer(A, Selection(MONEYLINE, "TOR"), 1666)
BOS_ML = offer(A, Selection(MONEYLINE, "BOS"), 2300)
OVER_65 = offer(A, Selection(TOTAL, OVER, 6.5), 1909)
COL_ML = offer(B, Selection(MONEYLINE, "COL"), 1800)
MATTHEWS_PTS = offer(A, Selection(POINTS, OVER, 1.5, MATTHEWS, "Auston Matthews"), 2050)
MATTHEWS_GOAL = offer(A, Selection(ANYTIME_GOAL, YES, None, MATTHEWS, "Auston Matthews"), 2200)
PASTRNAK_GOAL = offer(A, Selection(ANYTIME_GOAL, YES, None, PASTRNAK, "David Pastrnak"), 2400)
OFFERED = [TOR_ML, BOS_ML, OVER_65, COL_ML, MATTHEWS_PTS, MATTHEWS_GOAL, PASTRNAK_GOAL]
GAMES = [TOR_ML, BOS_ML, OVER_65, COL_ML]  # no props


def key(o: Offer) -> str:
    return offer_key(o.game_id, o.selection)


def test_the_kind_follows_from_the_legs():
    assert same_game_id([]) is None and same_game_id([TOR_ML]) is None
    assert kind([TOR_ML]) == "Game bet" and kind([MATTHEWS_PTS]) == "Player bet"
    assert kind([TOR_ML, COL_ML]) == "2-leg parlay" and same_game_id([TOR_ML, COL_ML]) is None
    assert kind([TOR_ML, MATTHEWS_PTS]) == "Same game parlay"
    assert same_game_id([TOR_ML, MATTHEWS_PTS]) == A
    assert same_game_factor([TOR_ML, MATTHEWS_PTS], FACTOR) == FACTOR
    assert same_game_factor([TOR_ML, COL_ML], FACTOR) is None


def test_one_more_leg_fits_the_tree():
    assert all(fits([], o, 10) for o in OFFERED)
    # a one-leg slip: another game (a parlay) or more bets on its game
    assert fits([TOR_ML], COL_ML, 10) and fits([TOR_ML], MATTHEWS_PTS, 10)
    assert not fits([TOR_ML], BOS_ML, 10) and not fits([TOR_ML], OVER_65, 10)  # one game bet
    # a parlay: one leg per game
    assert not fits([TOR_ML, COL_ML], MATTHEWS_PTS, 10)
    # a same game parlay: its game only, one bet per player
    assert not fits([TOR_ML, MATTHEWS_PTS], COL_ML, 10)
    assert not fits([TOR_ML, MATTHEWS_PTS], MATTHEWS_GOAL, 10)
    assert fits([TOR_ML, MATTHEWS_PTS], PASTRNAK_GOAL, 10)
    assert not fits([TOR_ML], COL_ML, 1)  # full


def test_which_games_and_bets_one_more_leg_may_take():
    assert leg_games([], OFFERED, max_legs=10, props_offered=True) == {A, B}
    # a game bet without props: nothing left on its game, so another game only
    assert adds([TOR_ML], GAMES, max_legs=10, props_offered=False) == (True, False)
    assert leg_games([TOR_ML], GAMES, max_legs=10, props_offered=False) == {B}
    assert leg_games([TOR_ML], OFFERED, max_legs=10, props_offered=True) == {A, B}
    assert leg_games([TOR_ML, MATTHEWS_PTS], OFFERED, max_legs=10, props_offered=True) == {A}
    assert leg_games([TOR_ML, COL_ML], OFFERED, max_legs=10, props_offered=True) == set()
    assert leg_games([TOR_ML], OFFERED, max_legs=1, props_offered=True) == set()
    assert leg_offers([TOR_ML], OFFERED, A, 10) == [MATTHEWS_PTS, MATTHEWS_GOAL, PASTRNAK_GOAL]
    assert leg_offers([MATTHEWS_PTS], OFFERED, A, 10) == [TOR_ML, BOS_ML, OVER_65, PASTRNAK_GOAL]
    assert leg_offers([TOR_ML], OFFERED, B, 10) == [COL_ML]
    assert bet_types(OFFERED, A, True) == [MONEYLINE, TOTAL, PROPS]
    assert bet_types(OFFERED, B, False) == [MONEYLINE]


def test_more_bets_on_the_slips_game_are_player_bets_only():
    """vezina-kv6: a slip's own game grows by player bets, so that way is open
    exactly while props are offered, whatever game bets its game has left."""
    assert adds([MATTHEWS_PTS], GAMES, max_legs=10, props_offered=False) == (True, False)
    assert leg_games([MATTHEWS_PTS], GAMES, max_legs=10, props_offered=False) == {B}
    sgp = [TOR_ML, MATTHEWS_PTS]
    assert adds(sgp, GAMES, max_legs=10, props_offered=False) == (False, False)
    assert adds(sgp, [], max_legs=10, props_offered=True) == (False, True)  # fetched when picked
    assert adds(sgp, OFFERED, max_legs=2, props_offered=True) == (False, False)  # full
    for props_offered in (True, False):
        state = BetSlip(10, props_offered, list(GAMES), legs=[MATTHEWS_PTS])
        assert state.adds() == adds([MATTHEWS_PTS], GAMES, max_legs=10, props_offered=props_offered)
        assert state.branches() == (True, props_offered)


def test_the_panel_follows_the_same_tree():
    state = BetSlip(10, True, list(OFFERED), legs=[TOR_ML])
    assert state.adds() == adds([TOR_ML], OFFERED, max_legs=10, props_offered=True)
    assert state.kind() == kind([TOR_ML])
    assert state.draft() == Draft((key(TOR_ML),), None, False)


def test_draft_legs_says_which_legs_a_placing_refuses():
    moved = offer(A, Selection(TOTAL, OVER, 5.5), 1800)  # a line no longer offered
    draft = Draft((*(key(o) for o in (TOR_ML, moved, COL_ML, BOS_ML)), "nonsense"))
    found, refused = draft_legs(draft, OFFERED, NOW)
    assert found == [TOR_ML, None, COL_ML, BOS_ML, None]
    assert refused == {
        1: GONE_OFF_OFFER,
        3: repeat_error(BOS_ML.leg(START), TOR_ML.selection),
        4: GONE_OFF_OFFER,
    }
    assert kept(found, refused) == [TOR_ML, COL_ML]
    sgp = Draft.of([TOR_ML, MATTHEWS_PTS, MATTHEWS_GOAL], None, False)
    _, refused = draft_legs(sgp, OFFERED, NOW)
    assert refused == {
        2: same_game_clash([TOR_ML.selection, MATTHEWS_PTS.selection], MATTHEWS_GOAL.selection)
    }
    _, refused = draft_legs(Draft(sgp.legs[:1]), OFFERED, START)
    assert refused == {0: GONE_STARTED}


def test_a_parlays_running_cashout():
    priced = price([TOR_ML, COL_ML], 10, same_game_factor_milli=FACTOR, max_payout=0)
    assert priced.kind == "2-leg parlay" and priced.same_game_factor_milli is None
    # 10 x 1.666 = 16.66 -> 16; 10 x 1.666 x 1.8 = 29.988 -> 29 (the exact product, rounded once)
    assert priced.legs == (LegPrice(1666, 16), LegPrice(1800, 29))
    assert (priced.odds_milli, priced.payout) == (2998, 29)


def test_a_same_game_parlays_running_cashout_is_trimmed_as_placing_trims():
    legs = [TOR_ML, MATTHEWS_PTS, PASTRNAK_GOAL]
    priced = price(legs, 100, same_game_factor_milli=FACTOR, max_payout=0)
    assert priced.kind == "Same game parlay" and priced.same_game_factor_milli == FACTOR
    # leg 1 untrimmed; leg 2: 1.666 x 2.05 x 0.85 = 2.903...; leg 3: x 2.4 x 0.85 = 5.922...
    assert priced.legs == (
        LegPrice(1666, 166),
        LegPrice(2050, 290),
        LegPrice(2400, 592),
    )
    odds = [leg.odds_milli for leg in legs]
    for n, leg in enumerate(priced.legs, 1):  # each as placing that many legs would pay
        assert leg.cashout == payout(100, odds[:n], 0, FACTOR)
    assert priced.payout == payout(100, odds, 0, FACTOR) == 592


def test_the_price_is_capped_and_needs_a_stake():
    capped = price(
        [TOR_ML, MATTHEWS_PTS, PASTRNAK_GOAL], 100, same_game_factor_milli=FACTOR, max_payout=300
    )
    assert [leg.cashout for leg in capped.legs] == [166, 290, 300] and capped.payout == 300
    unstaked = price([TOR_ML], None, same_game_factor_milli=FACTOR, max_payout=0)
    assert unstaked.legs == (LegPrice(1666, None),) and unstaked.payout is None
    empty = price([], 10, same_game_factor_milli=FACTOR, max_payout=0)
    assert (empty.kind, empty.legs, empty.odds_milli, empty.payout) == (None, (), 1000, None)


def test_a_draft_is_priced_from_what_is_on_offer_now():
    draft = Draft((key(TOR_ML), "nonsense", key(COL_ML)), 10, True)
    found, refused = draft_legs(draft, OFFERED, NOW)
    assert found == [TOR_ML, None, COL_ML] and refused == {1: GONE_OFF_OFFER}
    priced = price_draft(draft, OFFERED, now=NOW, same_game_factor_milli=FACTOR, max_payout=0)
    assert priced.offers == (TOR_ML, None, COL_ML) and priced.refusals == {1: GONE_OFF_OFFER}
    assert priced.pricing == price(
        [TOR_ML, COL_ML], 10, same_game_factor_milli=FACTOR, max_payout=0
    )


def test_a_draft_round_trips_and_reads_its_picks():
    draft = Draft.of([TOR_ML, MATTHEWS_PTS], 25, True)
    assert draft == Draft((key(TOR_ML), key(MATTHEWS_PTS)), 25, True)
    assert Draft.from_json(draft.to_json()) == draft
    assert draft.picks() == [(A, TOR_ML.selection), (A, MATTHEWS_PTS.selection)]
    assert Draft(("nonsense",)).picks() == [None]
