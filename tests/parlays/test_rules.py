from datetime import UTC, datetime, timedelta

import pytest

from vezina.config import ParlaysConfig
from vezina.parlays import rules
from vezina.parlays.rules import (
    LOST,
    MONEYLINE,
    OPEN,
    OVER,
    PUCKLINE,
    PUSH,
    TOTAL,
    UNDER,
    VOID,
    WON,
    FinalScore,
    Leg,
    Limits,
    Selection,
    Slip,
)

NOW = datetime(2026, 12, 26, 18, tzinfo=UTC)
START = NOW + timedelta(hours=6)
TOR_WIN = Selection(MONEYLINE, "TOR")


def leg(
    game_id: int = 1,
    selection: Selection = TOR_WIN,
    odds_milli: int = 1909,
    *,
    away: str = "BOS",
    home: str = "TOR",
    start: datetime = START,
    priced_at: datetime = NOW - timedelta(minutes=5),
) -> Leg:
    return Leg(
        game_id=game_id,
        away=away,
        home=home,
        start=start,
        selection=selection,
        odds_milli=odds_milli,
        bookmaker="draftkings",
        priced_at=priced_at,
        provider="theoddsapi",
        event_id=f"ev{game_id}",
    )


# ---- odds math --------------------------------------------------------------


@pytest.mark.parametrize(
    ("american", "milli"),
    [(-110, 1909), (-150, 1666), (+150, 2500), (-100, 2000), (+100, 2000), (-200, 1500),
     (+105, 2050), (-115, 1869), (-1000, 1100), (+1250, 13500)],
)  # fmt: skip
def test_american_to_milli_rounds_down(american, milli):
    assert rules.american_to_milli(american) == milli


@pytest.mark.parametrize("american", [-99, 0, 50, 99])
def test_american_odds_between_minus_and_plus_100_do_not_exist(american):
    with pytest.raises(ValueError):
        rules.american_to_milli(american)


def test_decimal_to_milli_is_exact_and_floors():
    assert rules.decimal_to_milli(1.91) == 1910  # not 1909 from 1909.999...
    assert rules.decimal_to_milli("1.9099") == 1909
    assert rules.decimal_to_milli(2.5) == 2500
    assert rules.decimal_to_milli(1.0011) == 1001
    for bad in (1.0, 0.5, "1.0009"):
        with pytest.raises(ValueError):
            rules.decimal_to_milli(bad)


def test_display_odds():
    assert [rules.decimal_text(m) for m in (1909, 2500, 2000, 1910, 13500)] == [
        "1.909",
        "2.50",
        "2.00",
        "1.91",
        "13.50",
    ]
    assert [rules.american_text(m) for m in (1909, 1666, 2500, 2000, 1500, 1869)] == [
        "-110",
        "-150",
        "+150",
        "+100",
        "-200",
        "-115",
    ]
    with pytest.raises(ValueError):
        rules.american_text(1000)


def test_combined_odds_and_payout_are_integer_floors():
    assert rules.combined_odds([1909]) == 1909
    assert rules.combined_odds([1909, 2500]) == 4772  # 4.7725 rounded down
    assert rules.combined_odds([]) == 1000
    # a game or player bet: floor(stake x odds)
    assert rules.payout(10, [1909]) == 19
    assert rules.payout(100, [1909]) == 190
    # parlay on the exact product, not the rounded combined odds
    assert rules.payout(1000, [1909, 2500]) == 4772
    assert rules.payout(10_000, [1909, 2500]) == 47725
    assert rules.payout(7, [1666, 1666, 1666]) == 32  # 7 x 4.6242...
    assert rules.payout(50, []) == 50  # no odds: the stake back


def test_max_payout_caps_but_never_below_the_stake():
    assert rules.payout(100, [2500, 2500], max_payout=500) == 500
    assert rules.payout(100, [2500, 2500], max_payout=0) == 625  # 0 = no cap
    assert rules.payout(100, [2500], max_payout=1000) == 250  # under the cap
    assert rules.payout(100, [2500], max_payout=50) == 100


def test_slip_kind():
    """vezina-l09: one leg is a game bet, or a player bet when it is a prop."""
    ml, total = Selection(MONEYLINE, "TOR"), Selection(TOTAL, OVER, 6.5)
    assert rules.slip_kind([ml]) == rules.GAME_BET == "Game bet"
    assert rules.slip_kind([Selection(rules.GOALS, OVER, 0.5, 8479318)]) == "Player bet"
    assert rules.PLAYER_BET == "Player bet"
    assert rules.slip_kind([ml, total, ml]) == "3-leg parlay"


# ---- validation -------------------------------------------------------------

STATES = {1: "FUT", 2: "PRE", 3: "FUT"}


def check(*legs: Leg, stake: int = 10, cash: int = 100, open_count: int = 0, **limits):
    return rules.slip_error(
        Slip(tuple(legs), stake),
        now=NOW,
        cash=cash,
        open_count=open_count,
        game_states=STATES,
        limits=limits_of(**limits),
    )


def limits_of(**overrides) -> Limits:
    """The [parlays] defaults' limits, with `overrides`."""
    return Limits.of(ParlaysConfig(**overrides))


def test_limits_from_the_config():
    limits = limits_of(max_stake=50, bet_max_age_minutes=15)
    assert (limits.max_legs, limits.max_open, limits.max_stake) == (10, 10, 50)
    assert limits.max_odds_age == timedelta(minutes=15)


def test_a_single_and_a_parlay_are_accepted():
    assert check(leg()) is None
    assert check(leg(1), leg(2, Selection(TOTAL, OVER, 6.5)), stake=100) is None
    assert check(leg(3, Selection(PUCKLINE, "BOS", 1.5))) is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "at least one leg"),
        ({"legs": 3, "max_legs": 2}, "at most 2 legs; this one has 3"),
        ({"same_game": True}, "One leg per game: BOS @ TOR is picked twice"),
        ({"selection": Selection(MONEYLINE, "MTL")}, "MTL isn't a side of the moneyline"),
        ({"selection": Selection(TOTAL, "TOR", 6.5)}, "TOR isn't a side of the total"),
        ({"selection": Selection("props", "TOR")}, "Unknown market"),
        ({"selection": Selection(TOTAL, OVER)}, "takes a line"),
        ({"selection": Selection(MONEYLINE, "TOR", 1.5)}, "takes no line"),
        ({"odds_milli": 1000}, "No valid odds"),
        ({"start": NOW}, "already started"),
        ({"game_id": 9}, "already started"),  # no longer pre-game (or unknown)
        ({"priced_at": NOW - timedelta(minutes=61)}, "odds for BOS @ TOR are 61 minutes old"),
        ({"stake": 0}, "Stake at least 1 point"),
        ({"stake": 60, "max_stake": 50}, "most you can stake is 50 points"),
        ({"stake": 101}, "You have 100 points in cash"),
        ({"open_count": 10}, "already have 10 open bets (the most is 10)"),
        ({"open_count": 2, "max_open": 2}, "the most is 2"),
    ],
)
def test_every_refusal(kwargs, message):
    count = kwargs.pop("legs", 1)
    stake = kwargs.pop("stake", 10)
    open_count = kwargs.pop("open_count", 0)
    limits = {k: kwargs.pop(k) for k in ("max_legs", "max_stake", "max_open") if k in kwargs}
    if kwargs.pop("same_game", False):
        legs = [leg(1), leg(1, Selection(TOTAL, UNDER, 5.5))]
    elif message == "at least one leg":
        legs = []
    else:
        legs = [leg(**kwargs)] + [leg(g) for g in range(2, count + 1)]
    states = {**STATES, 9: "LIVE"}
    error = rules.slip_error(
        Slip(tuple(legs), stake),
        now=NOW,
        cash=100,
        open_count=open_count,
        game_states=states,
        limits=limits_of(**limits),
    )
    assert error is not None and message in error


def test_a_payout_past_the_ceiling_is_refused_even_when_capped():
    """A long shot that could pay past PAYOUT_CEILING (SQLite's integers) is
    refused, a max_payout cap or not: its combined odds would overflow the
    bet's odds_milli (vezina-gcm.4, V-28)."""
    long_shots = [leg(1, odds_milli=100_000_000), leg(2, odds_milli=100_000_000)]
    long_shots += [leg(3, odds_milli=100_000_000)]
    slip = Slip(tuple(long_shots), 100)
    assert rules.payout(100, [100_000_000] * 3) > rules.PAYOUT_CEILING
    assert "could pay more than 1,000,000,000,000,000 points" in (
        check(*long_shots, stake=100) or ""
    )
    assert rules.payout_error(slip) is not None
    assert "could pay more than" in (check(*long_shots, stake=100, max_payout=5000) or "")


def test_one_started_game_refuses_the_whole_slip():
    late = leg(2, start=NOW - timedelta(minutes=1))
    assert "BOS @ TOR has already started" in (check(leg(1), late) or "")


def test_open_limit_error():
    assert rules.open_limit_error(9, 10) is None
    assert "10 open bets" in (rules.open_limit_error(10, 10) or "")


# ---- grading ----------------------------------------------------------------


def score(away_goals: int, home_goals: int) -> FinalScore:
    return FinalScore("BOS", "TOR", away_goals, home_goals)


@pytest.mark.parametrize(
    ("selection", "final", "grade"),
    [
        (Selection(MONEYLINE, "TOR"), score(2, 3), WON),
        (Selection(MONEYLINE, "BOS"), score(2, 3), LOST),
        (Selection(MONEYLINE, "BOS"), score(4, 3), WON),  # OT/SO winner credited a goal
        (Selection(PUCKLINE, "TOR", -1.5), score(2, 4), WON),
        (Selection(PUCKLINE, "TOR", -1.5), score(2, 3), LOST),  # an OT win doesn't cover
        (Selection(PUCKLINE, "BOS", 1.5), score(2, 3), WON),
        (Selection(PUCKLINE, "BOS", 1.5), score(1, 3), LOST),
        (Selection(PUCKLINE, "TOR", -2.0), score(1, 3), PUSH),  # whole line hit exactly
        (Selection(PUCKLINE, "BOS", 2.0), score(1, 3), PUSH),
        (Selection(TOTAL, OVER, 6.5), score(4, 3), WON),  # 3-3, shootout: the NHL's 4-3
        (Selection(TOTAL, OVER, 6.5), score(3, 3), LOST),
        (Selection(TOTAL, UNDER, 6.5), score(4, 3), LOST),  # shootout goal counted
        (Selection(TOTAL, UNDER, 7.5), score(4, 3), WON),
        (Selection(TOTAL, OVER, 6.0), score(3, 3), PUSH),
        (Selection(TOTAL, UNDER, 6.0), score(3, 3), PUSH),
    ],
)
def test_grade_leg(selection, final, grade):
    assert rules.grade_leg(selection, final) == grade


def test_grade_leg_rejects_picks_not_on_the_game():
    for selection in (
        Selection(MONEYLINE, "MTL"),
        Selection(TOTAL, "TOR", 5.5),
        Selection(TOTAL, OVER),
        Selection(PUCKLINE, "TOR"),
    ):
        with pytest.raises(ValueError):
            rules.grade_leg(selection, score(1, 2))


# ---- slip results -----------------------------------------------------------


def test_a_straight_bet_pays_stake_times_odds_or_refunds():
    assert rules.slip_result(10, [(1909, WON)]) == (WON, 19)
    assert rules.slip_result(10, [(1909, LOST)]) == (LOST, 0)
    assert rules.slip_result(10, [(1909, PUSH)]) == (VOID, 10)
    assert rules.slip_result(10, [(1909, VOID)]) == (VOID, 10)
    assert rules.slip_result(10, [(1909, None)]) == (OPEN, 0)


def test_a_lost_leg_loses_at_once_with_legs_pending():
    assert rules.slip_result(10, [(1909, None), (2500, LOST), (1666, None)]) == (LOST, 0)


def test_pending_legs_keep_it_open():
    assert rules.slip_result(10, [(1909, WON), (2500, None)]) == (OPEN, 0)


def test_push_and_void_legs_drop_out_at_one():
    assert rules.slip_result(100, [(1909, WON), (2500, PUSH), (1666, WON)]) == (
        WON,
        rules.payout(100, [1909, 1666]),
    )
    # reduced to one leg: pays as a game or player bet
    assert rules.slip_result(100, [(1909, VOID), (2500, WON)]) == (WON, 250)
    assert rules.slip_result(100, [(1909, VOID), (2500, PUSH)]) == (VOID, 100)


def test_a_won_slip_is_capped():
    assert rules.slip_result(100, [(2500, WON), (2500, WON)], max_payout=300) == (WON, 300)


def test_a_win_paying_only_the_stake_back_settles_as_refunded():
    """A won bet whose payout is no more than its stake (a cap at or below
    the stake, a same game parlay re-priced below 1.00 after a void) is a
    refund, not a win (vezina-gcm.4, V-31: it was reported as won +0)."""
    assert rules.slip_result(100, [(2500, WON)], max_payout=50) == (VOID, 100)
    assert rules.slip_result(100, [(2500, WON)], max_payout=100) == (VOID, 100)
    assert rules.slip_result(100, [(2500, WON)], max_payout=101) == (WON, 101)
    sgp = [(1050, WON), (1060, WON), (3000, VOID)]  # 1.05 x 1.06 x 0.85 = 0.946
    assert rules.slip_result(100, sgp, 0, 850) == (VOID, 100)


# ---- player props (vezina-bra) ------------------------------------------------

MCDAVID = 8478402


def pick(market: str, side: str, point: float | None = None, player: int | None = MCDAVID):
    return Selection(market, side, point, player, "Connor McDavid")


def test_a_prop_names_its_player_by_id_not_by_name():
    assert pick(rules.POINTS, OVER, 1.5) == Selection(rules.POINTS, OVER, 1.5, MCDAVID, "C. McD")
    assert pick(rules.POINTS, OVER, 1.5) != pick(rules.POINTS, OVER, 1.5, 8477934)
    assert pick(rules.POINTS, OVER, 1.5).is_prop and not TOR_WIN.is_prop
    assert set(rules.PROP_MARKETS) == set(rules.STAT_FIELDS) | set(rules.SCORER_MARKETS)


def test_props_are_accepted_as_legs():
    assert check(leg(selection=pick(rules.SHOTS, UNDER, 3.5))) is None
    assert check(leg(selection=pick(rules.ANYTIME_GOAL, rules.YES))) is None
    assert check(leg(selection=pick(rules.SAVES, OVER, 25.0)), leg(2)) is None


@pytest.mark.parametrize(
    ("selection", "message"),
    [
        (pick(rules.POINTS, OVER, 1.5, None), "needs its player"),
        (pick(rules.POINTS, OVER, 1.5, 0), "needs its player"),
        (pick(rules.POINTS, rules.YES, 1.5), "yes isn't a side of Connor McDavid's points"),
        (pick(rules.POINTS, OVER), "needs a line like 0.5"),
        (pick(rules.POINTS, OVER, 0), "needs a line like 0.5"),
        (pick(rules.POINTS, OVER, 1.25), "needs a line like 0.5"),
        (pick(rules.SAVES, OVER, 100.5), "needs a line like 0.5"),
        (pick(rules.FIRST_GOAL, OVER), "over isn't a side of Connor McDavid's first_goal"),
        (pick(rules.LAST_GOAL, rules.NO, 0.5), "takes no line"),
        (Selection(MONEYLINE, "TOR", None, MCDAVID), "isn't a player bet"),
    ],
)
def test_prop_refusals(selection, message):
    error = check(leg(selection=selection))
    assert error is not None and message in error


def test_a_prop_and_another_leg_on_its_game_are_refused():
    """Same-game legs move together (his goal, his point, his team's win):
    multiplying their odds would overpay, so a game still takes one leg."""
    goal = leg(1, pick(rules.ANYTIME_GOAL, rules.YES))
    error = check(goal, leg(1, pick(rules.POINTS, OVER, 0.5)))
    assert error is not None and error.startswith("One leg per game: BOS @ TOR is picked twice")
    assert check(goal, leg(1)) == error
    assert check(goal, leg(2, pick(rules.ANYTIME_GOAL, rules.YES))) is None  # his next game


LINE = rules.PlayerLine(played=True, goals=1, assists=1, points=2, shots=4, blocks=0, pp_points=1)
GOALIE = rules.PlayerLine(played=True, goalie=True, started=True, saves=28)
RELIEF = rules.PlayerLine(played=True, goalie=True, started=False, saves=9)
STATS_OF_GAME = rules.GameStats(
    {MCDAVID: LINE, 1: GOALIE, 2: RELIEF, 3: rules.PlayerLine(played=False)},
    first_scorer=MCDAVID,
    last_scorer=5,
)


@pytest.mark.parametrize(
    ("selection", "verdict"),
    [
        (pick(rules.POINTS, OVER, 1.5), (WON, None)),
        (pick(rules.POINTS, UNDER, 1.5), (LOST, None)),
        (pick(rules.POINTS, OVER, 2.0), (PUSH, None)),  # a whole line hit exactly
        (pick(rules.GOALS, OVER, 0.5), (WON, None)),
        (pick(rules.ASSISTS, UNDER, 0.5), (LOST, None)),
        (pick(rules.SHOTS, OVER, 4.5), (LOST, None)),
        (pick(rules.BLOCKS, UNDER, 0.5), (WON, None)),
        (pick(rules.PP_POINTS, OVER, 0.5), (WON, None)),
        (pick(rules.ANYTIME_GOAL, rules.YES), (WON, None)),
        (pick(rules.ANYTIME_GOAL, rules.NO), (LOST, None)),
        (pick(rules.FIRST_GOAL, rules.YES), (WON, None)),
        (pick(rules.LAST_GOAL, rules.YES), (LOST, None)),
        (pick(rules.LAST_GOAL, rules.NO), (WON, None)),
        (pick(rules.SAVES, OVER, 27.5, 1), (WON, None)),
        (pick(rules.SAVES, UNDER, 27.5, 2), (VOID, "the goalie didn't start")),
        (pick(rules.SAVES, OVER, 0.5, MCDAVID), (VOID, "the goalie didn't start")),
        (pick(rules.GOALS, OVER, 0.5, 3), (VOID, "the player didn't play")),  # 0:00 on ice
        (pick(rules.GOALS, OVER, 0.5, 4), (VOID, "the player didn't play")),  # not dressed
        (pick(rules.FIRST_GOAL, rules.YES, None, 4), (VOID, "the player didn't play")),
    ],
)
def test_grade_prop(selection, verdict):
    assert rules.grade_prop(selection, STATS_OF_GAME) == verdict


def test_a_game_without_goals_before_the_shootout_has_no_scorer():
    stats = rules.GameStats({MCDAVID: LINE}, first_scorer=None, last_scorer=None)
    assert rules.grade_prop(pick(rules.FIRST_GOAL, rules.YES), stats) == (LOST, None)
    assert rules.grade_prop(pick(rules.LAST_GOAL, rules.NO), stats) == (WON, None)


def test_props_and_game_markets_grade_apart():
    with pytest.raises(ValueError):
        rules.grade_leg(pick(rules.POINTS, OVER, 1.5), score(1, 2))
    for selection in (
        TOR_WIN,
        pick(rules.POINTS, rules.YES, 1.5),
        pick(rules.POINTS, OVER, None),
        pick(rules.ANYTIME_GOAL, OVER),
    ):
        with pytest.raises(ValueError):
            rules.grade_prop(selection, STATS_OF_GAME)


# ---- same game parlays (vezina-nna) -------------------------------------------

NYLANDER, PASTRNAK = 8477939, 8477956
SGP = 850  # [parlays] same_game_factor 0.85, in thousandths


def player(market: str, side: str, point: float | None, player_id: int, name: str):
    return Selection(market, side, point, player_id, name)


MCDAVID_POINTS = pick(rules.POINTS, OVER, 1.5)
NYLANDER_GOAL = player(rules.ANYTIME_GOAL, rules.YES, None, NYLANDER, "William Nylander")


def sgp_check(*legs: Leg, stake: int = 10, factor: int = SGP, **limits):
    return rules.slip_error(
        Slip(tuple(legs), stake, factor),
        now=NOW,
        cash=100,
        open_count=0,
        game_states=STATES,
        limits=limits_of(**limits),
    )


def test_factor_milli_reads_the_setting_in_thousandths():
    assert [rules.factor_milli(f) for f in (0.85, 0.9, 1, 0.001, 0.875)] == [850, 900, 1000, 1, 875]


def test_a_same_game_parlay_is_trimmed_once_per_leg_after_the_first():
    assert rules.combined_odds([1666, 2050]) == 3415  # as before: 3.4153
    assert rules.combined_odds([1666, 2050], SGP) == 2903  # 3.4153 x 0.85 = 2.903005
    assert rules.combined_odds([1666, 2050, 2200], SGP) == 5428  # 7.51366 x 0.85 x 0.85
    assert rules.combined_odds([1666], SGP) == 1666  # one leg: nothing to trim
    assert rules.combined_odds([1666, 2050], 1000) == 3415  # 1.0 trims nothing
    # on the exact product, rounded down once, not on the rounded odds
    assert rules.payout(100, [1666, 2050], 0, SGP) == 290
    assert rules.payout(1_000_000, [1666, 2050], 0, SGP) == 2_903_005  # not 2,903,000
    assert rules.payout(100, [1666], 0, SGP) == 166
    assert rules.payout(100, [3000, 3000], 500, SGP) == 500  # max_payout caps it (765)
    assert rules.payout(100, [1080, 1080], 0, SGP) == 100  # 99.14: never under the stake


def test_a_same_game_parlay_is_named_so():
    ml = Selection(MONEYLINE, "TOR")
    assert rules.slip_kind([ml] * 3, same_game=True) == rules.SAME_GAME_PARLAY
    assert rules.SAME_GAME_PARLAY == "Same game parlay"
    assert rules.slip_kind([ml], same_game=True) == "Game bet"
    assert rules.slip_kind([ml] * 3) == "3-leg parlay"


def test_a_same_game_parlay_takes_one_game_bet_and_one_bet_per_player():
    ml, total = leg(1, TOR_WIN, 1666), leg(1, Selection(TOTAL, OVER, 6.5))
    points, goal = leg(1, MCDAVID_POINTS, 2050), leg(1, NYLANDER_GOAL, 2200)
    assert rules.same_game_error([ml, points, goal]) is None
    assert rules.same_game_error([points, goal]) is None  # player bets only
    refusals = [
        ([ml], "needs 2 legs or more on its game; one leg is a game or player bet"),
        ([ml, leg(2, MCDAVID_POINTS, away="COL", home="MIN")], "BOS @ TOR and COL @ MIN are two"),
        ([ml, total], "takes one game bet (winner, puck line or total)"),
        ([points, ml, leg(1, Selection(PUCKLINE, "TOR", -1.5))], "takes one game bet"),
        ([points, leg(1, pick(rules.ANYTIME_GOAL, rules.YES))], "Connor McDavid is picked twice"),
    ]
    for legs, message in refusals:
        error = rules.same_game_error(legs)
        assert error is not None and message in error, message


def test_a_same_game_parlay_never_backs_two_players_to_score_the_same_goal():
    def scorer(market: str, side: str, player_id: int, name: str) -> Leg:
        return leg(1, player(market, side, None, player_id, name), 9000)

    first = scorer(rules.FIRST_GOAL, rules.YES, MCDAVID, "Connor McDavid")
    error = rules.same_game_error([first, scorer(rules.FIRST_GOAL, rules.YES, NYLANDER, "W. N")])
    assert error == (
        "Only one player can score the game's first goal: Connor McDavid and W. N are both "
        "picked to."
    )
    last = scorer(rules.LAST_GOAL, rules.YES, NYLANDER, "William Nylander")
    assert "the game's last goal" in (
        rules.same_game_error([last, scorer(rules.LAST_GOAL, rules.YES, PASTRNAK, "D. P")]) or ""
    )
    # backing one not to, or one the first goal and another the last, can both win
    assert rules.same_game_error([first, scorer(rules.FIRST_GOAL, rules.NO, PASTRNAK, "D")]) is None
    assert rules.same_game_error([first, last]) is None
    assert rules.same_game_clash([first.selection], TOR_WIN) is None


def test_slip_error_checks_a_same_game_parlay_with_the_other_rules():
    ml, points = leg(1, TOR_WIN, 1666), leg(1, MCDAVID_POINTS, 2050)
    assert sgp_check(ml, points) is None
    assert "takes one game bet" in (sgp_check(ml, leg(1, Selection(TOTAL, UNDER, 5.5))) or "")
    assert "at most 1 legs; this one has 2" in (sgp_check(ml, points, max_legs=1) or "")
    late = leg(1, NYLANDER_GOAL, 2200, start=NOW)
    assert "has already started" in (sgp_check(ml, points, late) or "")
    assert "You have 100 points in cash" in (sgp_check(ml, points, stake=101) or "")
    # a parlay still takes one leg per game: a same game parlay combines a game's bets
    assert check(ml, points) == (
        "One leg per game: BOS @ TOR is picked twice (to combine them, make it a same game "
        "parlay in `/bet`)."
    )
    assert "so they can't be combined" in (check(ml, leg(1, Selection(TOTAL, OVER, 6.5))) or "")


def test_a_same_game_parlay_its_trim_leaves_at_one_or_less_is_refused():
    short = (leg(1, MCDAVID_POINTS, 1080), leg(1, NYLANDER_GOAL, 1080))  # 1.1664 x 0.85
    assert sgp_check(*short) == (
        "Trimmed for a same game parlay, these legs' odds come to 0.991: a win would pay back "
        "no more than the stake. Take the shortest leg off or add a longer shot."
    )
    assert sgp_check(*short, factor=900) is None  # 1.04976
    assert check(leg(1, MCDAVID_POINTS, 1080), leg(2, NYLANDER_GOAL, 1080)) is None  # a parlay


def test_a_same_game_parlays_payout_ceiling_counts_its_odds_untrimmed():
    """A void re-prices the legs left, which may then pay more than all of
    them trimmed: never more than their odds untrimmed."""
    legs = (leg(1, MCDAVID_POINTS, 200_000_000), leg(1, NYLANDER_GOAL, 200_000_000))
    assert rules.payout(10**5, [200_000_000] * 2, 0, 1) < rules.PAYOUT_CEILING
    assert rules.payout_error(Slip(legs, 10**5, 1)) is not None


def test_a_same_game_parlay_is_re_priced_on_its_legs_left():
    def result(*legs: tuple[int, str | None], max_payout: int = 0):
        return rules.slip_result(100, legs, max_payout, SGP)

    assert result((1666, WON), (2050, WON), (2200, WON)) == (WON, 542)  # 5.4286
    assert result((1666, WON), (2050, VOID), (2200, WON)) == (WON, 311)  # 1.666 x 2.2 x 0.85
    assert result((1666, WON), (2050, PUSH), (2200, WON)) == (WON, 311)  # a push the same
    assert result((1666, VOID), (2050, PUSH), (2200, WON)) == (WON, 220)  # one left: straight
    assert result((1666, VOID), (2050, VOID)) == (VOID, 100)  # every leg void: refunded
    assert result((1666, VOID), (2050, LOST), (2200, None)) == (LOST, 0)
    assert result((1666, WON), (2050, None)) == (OPEN, 0)
    # the trim is per leg left: dropping a short leg can pay more than all of them
    assert rules.payout(100, [1100, 5000], 0, SGP) == 467
    assert result((1100, VOID), (5000, WON)) == (WON, 500)
    assert result((1100, VOID), (5000, WON), max_payout=480) == (WON, 480)
    # re-priced to 0.991, never under the stake: refunded (vezina-gcm.4, V-31)
    assert result((1080, WON), (1080, WON), (3000, VOID)) == (VOID, 100)
