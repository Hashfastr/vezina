from datetime import UTC, datetime, timedelta

from vezina.stocks.worth import Change, worth_history

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC)
START = NOW - timedelta(days=14)


def day(n: int) -> datetime:
    return START + timedelta(days=n)


def test_a_quiet_wallet_is_flat_from_start_to_now():
    assert worth_history(100, {}, 0, [], {}, {}, START, NOW) == [(START, 100), (NOW, 100)]


def test_a_lost_bet_is_worked_back_from_the_wallet_now():
    """100 cash, 50 staked on day 2 (worth still 100), lost on day 3: 50."""
    changes = [
        Change(day(2), cash=-50, open_stakes=50),
        Change(day(3), cash=0, open_stakes=-50),
    ]
    history = worth_history(50, {}, 0, changes, {}, {}, START, NOW)
    assert history == [(START, 100), (day(3), 50), (NOW, 50)]


def test_income_and_grants_add_cash():
    changes = [Change(day(1), cash=25), Change(day(2), cash=25)]
    assert worth_history(150, {}, 0, changes, {}, {}, START, NOW) == [
        (START, 100),
        (day(1), 125),
        (day(2), 150),
        (NOW, 150),
    ]


def test_shares_are_valued_at_each_moments_price_and_now_at_the_current_one():
    # bought 2 TOR at 30 on day 1; TOR went to 35 on day 5; the current price is 40
    changes = [Change(day(1), cash=-60, team="TOR", shares=2)]
    prices = {"TOR": [(day(-30), 30), (day(5), 35)], "CHI": [(day(4), 9)]}
    history = worth_history(40, {"TOR": 2}, 0, changes, prices, {"TOR": 40}, START, NOW)
    assert history == [(START, 100), (day(5), 110), (NOW, 120)]


def test_changes_before_the_start_are_already_in_the_wallet():
    changes = [Change(START - timedelta(days=1), cash=25)]
    assert worth_history(125, {}, 0, changes, {}, {}, START, NOW) == [
        (START, 125),
        (NOW, 125),
    ]


def test_a_brand_new_account_is_one_point():
    assert worth_history(100, {}, 0, [], {}, {}, NOW, NOW) == [(NOW, 100)]
