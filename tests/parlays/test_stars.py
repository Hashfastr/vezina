from datetime import UTC, date, datetime, timedelta

from vezina.parlays import example, stars
from vezina.parlays.rules import LOST, MONEYLINE, OPEN, VOID, WON, Leg, Selection
from vezina.parlays.stars import Star
from vezina.parlays.store import Parlay, PlacedLeg

DAY = date(2026, 12, 26)  # a Saturday
EVENING = datetime(2026, 12, 27, 0, 30, tzinfo=UTC)  # Sat 7:30 PM ET
SETTLED = datetime(2026, 12, 27, 3, tzinfo=UTC)
EXAMPLE_ID = example.EXAMPLE_GAMES[0].game_id


def leg(start: datetime = EVENING, game_id: int = 2026020500) -> PlacedLeg:
    placed = Leg(
        game_id=game_id,
        away="BOS",
        home="TOR",
        start=start,
        selection=Selection(MONEYLINE, "TOR"),
        odds_milli=2000,
        bookmaker="draftkings",
        priced_at=start - timedelta(hours=1),
        provider="nhl",
        event_id=str(game_id),
    )
    return PlacedLeg(1, 1, placed, None, None, None)


def bet(
    user_id: int = 1,
    status: str = WON,
    stake: int = 10,
    payout: int | None = 20,
    *,
    legs: tuple[PlacedLeg, ...] | None = None,
    settled: datetime | None = SETTLED,
    bet_id: int = 1,
) -> Parlay:
    return Parlay(
        id=bet_id,
        user_id=user_id,
        stake=stake,
        odds_milli=2000,
        potential_payout=stake * 2,
        status=status,
        payout=None if status == OPEN else payout,
        placed_at=EVENING - timedelta(hours=2),
        settled_at=None if status == OPEN else settled,
        message=None,
        void_reason=None,
        legs=legs or (leg(),),
    )


def everyone(user_id: int) -> bool:
    return True


# ---- which day a bet belongs to ----------------------------------------------


def test_a_bet_belongs_to_its_last_legs_eastern_date():
    late = datetime(2026, 12, 27, 3, 30, tzinfo=UTC)  # Sat 10:30 PM ET: still Saturday
    assert stars.bet_day(bet(legs=(leg(late),))) == DAY
    two_nights = bet(legs=(leg(EVENING), leg(EVENING + timedelta(days=1))))
    assert stars.bet_day(two_nights) == DAY + timedelta(days=1)
    start, end = stars.day_bounds(DAY)
    assert (start, end) == (
        datetime(2026, 12, 26, 5, tzinfo=UTC),
        datetime(2026, 12, 27, 5, tzinfo=UTC),
    )


def test_day_bounds_follow_daylight_saving_time():
    assert stars.day_bounds(date(2026, 7, 4))[0] == datetime(2026, 7, 4, 4, tzinfo=UTC)


def test_of_day_keeps_the_days_bets_and_the_example_games_only_with_debug():
    today = bet(bet_id=1)
    tomorrow = bet(bet_id=2, legs=(leg(EVENING), leg(EVENING + timedelta(days=1))))
    on_example = bet(bet_id=3, legs=(leg(EVENING), leg(EVENING, game_id=EXAMPLE_ID)))
    found = [today, tomorrow, on_example]
    assert stars.of_day(found, DAY, debug=False) == [today]
    assert stars.of_day(found, DAY, debug=True) == [today, on_example]
    assert stars.of_day(found, DAY + timedelta(days=1), debug=False) == [tomorrow]


# ---- when a day is due -------------------------------------------------------


def test_the_day_due_is_yesterday_eastern():
    assert stars.due_day(datetime(2026, 12, 27, 4, 59, tzinfo=UTC)) == DAY - timedelta(days=1)
    assert stars.due_day(datetime(2026, 12, 27, 5, tzinfo=UTC)) == DAY
    assert stars.due_day(datetime(2026, 12, 28, 4, 59, tzinfo=UTC)) == DAY


def test_a_day_is_ready_once_over_and_settled_or_at_noon_the_next_day():
    midnight = datetime(2026, 12, 27, 5, tzinfo=UTC)
    noon = datetime(2026, 12, 27, 17, tzinfo=UTC)
    settled, still_open = [bet()], [bet(), bet(status=OPEN, bet_id=2)]
    assert not stars.ready(DAY, midnight - timedelta(seconds=1), settled)  # not over yet
    assert stars.ready(DAY, midnight, settled)
    assert stars.ready(DAY, midnight, [])
    assert not stars.ready(DAY, noon - timedelta(seconds=1), still_open)
    assert stars.ready(DAY, noon, still_open)
    assert stars.post_by(DAY) == noon
    assert stars.still_open(still_open) == 1


# ---- the stars ---------------------------------------------------------------


def test_stars_rank_members_by_the_days_profit_on_settled_bets():
    bets = [
        bet(1, WON, 10, 50, bet_id=1),  # +40
        bet(1, LOST, 30, 0, bet_id=2),  # -30: +10 in all
        bet(2, WON, 10, 25, bet_id=3),  # +15
        bet(2, VOID, 100, 100, bet_id=4),  # a refund counts 0
        bet(2, OPEN, 500, bet_id=5),  # open: not counted
        bet(3, WON, 10, 40, bet_id=6),  # +30
        bet(4, WON, 10, 15, bet_id=7),  # +5: 4th, left out
        bet(5, LOST, 10, 0, bet_id=8),  # lost: never a star
    ]
    top = stars.three_stars(bets, everyone)
    assert [(s.user_id, s.profit, s.best.id) for s in top] == [(3, 30, 6), (2, 15, 3), (1, 10, 1)]


def test_only_profit_above_zero_makes_a_star():
    even = [bet(1, WON, 10, 20, bet_id=1), bet(1, LOST, 10, 0, bet_id=2)]
    refunded = [bet(2, VOID, 10, 10, bet_id=3)]
    assert stars.three_stars([*even, *refunded], everyone) == []
    assert stars.three_stars([], everyone) == []


def test_ties_go_to_the_bigger_single_payout_then_the_earlier_settle():
    bets = [
        bet(1, WON, 10, 30, bet_id=1),  # +20, best paid 30
        bet(2, WON, 40, 60, bet_id=2),  # +20, best paid 60
        bet(3, WON, 40, 60, bet_id=3, settled=SETTLED - timedelta(minutes=5)),  # same, earlier
    ]
    assert [s.user_id for s in stars.three_stars(bets, everyone)] == [3, 2, 1]


def test_the_best_bet_is_the_won_bet_paying_the_most():
    bets = [
        bet(1, WON, 10, 30, bet_id=1),
        bet(1, WON, 50, 70, bet_id=2),
        bet(1, VOID, 500, 500, bet_id=3),  # pays more, but a refund
    ]
    assert stars.three_stars(bets, everyone)[0].best.id == 2


def test_members_who_left_are_skipped_and_the_next_moves_up():
    bets = [bet(1, WON, 10, 90, bet_id=1), bet(2, WON, 10, 50, bet_id=2)]
    top = stars.three_stars(bets, lambda user_id: user_id != 1)
    assert [s.user_id for s in top] == [2]


# ---- the post ----------------------------------------------------------------


def test_the_post_lists_the_first_star_first_with_profit_and_best_bet():
    parlay = bet(1, WON, 100, 1350, legs=(leg(), leg()), bet_id=12)
    top = [
        Star(1, 1250, parlay),
        Star(2, 300, bet(2, WON, 100, 400, bet_id=8)),
        Star(3, 40, bet(3, WON, 50, 90, bet_id=9)),
    ]
    assert stars.stars_text(DAY, top, open_bets=2) == (
        "**Three Stars: Sat Dec 26**\n"
        "The day's biggest betting winners, by profit:\n"
        "⭐⭐⭐ <@1>: +1250 points · best bet: 2-leg parlay, paid 1350\n"
        "⭐⭐ <@2>: +300 points · best bet: game bet, paid 400\n"
        "⭐ <@3>: +40 points · best bet: game bet, paid 90\n"
        "2 bets of the day are still open and aren't counted."
    )


def test_the_post_says_nothing_of_open_bets_when_all_settled():
    text = stars.stars_text(DAY, [Star(1, 10, bet())])
    assert text.splitlines()[-1] == "⭐⭐⭐ <@1>: +10 points · best bet: game bet, paid 20"
    assert stars.open_line(1) == "1 bet of the day is still open and isn't counted."
