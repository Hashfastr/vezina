import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest

from vezina.stocks import market
from vezina.stocks import store as stocks
from vezina.stocks.store import TradeError

PRICE = {"CHI": 10, "TOR": 3}
T0 = datetime(2026, 11, 1, tzinfo=UTC)


async def test_new_accounts_start_with_one_hundred(db):
    acct = await stocks.account(db, 1)
    assert acct.cash == market.STARTING and acct.holdings == {}


async def test_buy_and_sell(db):
    acct = await stocks.buy(db, 1, "CHI", 4, PRICE)
    assert acct.cash == 60 and acct.holdings == {"CHI": 4}
    sold, acct = await stocks.sell(db, 1, "CHI", 1, {**PRICE, "CHI": 15})
    assert sold == 1 and acct.cash == 75 and acct.holdings == {"CHI": 3}
    sold, acct = await stocks.sell(db, 1, "CHI", None, PRICE)  # all
    assert sold == 3 and acct.holdings == {}


async def test_refused_trades(db):
    with pytest.raises(TradeError, match="cost 110"):
        await stocks.buy(db, 1, "CHI", 11, PRICE)
    with pytest.raises(TradeError, match="don't own"):
        await stocks.sell(db, 1, "TOR", 1, PRICE)
    await stocks.buy(db, 1, "TOR", 2, PRICE)
    with pytest.raises(TradeError, match="only own 2"):
        await stocks.sell(db, 1, "TOR", 3, PRICE)
    with pytest.raises(TradeError, match="no price"):
        await stocks.buy(db, 1, "XXX", 1, PRICE)
    with pytest.raises(TradeError, match="no price"):
        await stocks.sell(db, 1, "TOR", 1, {"CHI": 10})


async def test_a_crash_is_not_covered_while_shares_are_held(db):
    await stocks.buy(db, 1, "CHI", 10, PRICE)  # all-in: cash 0, worth 100
    crashed = {**PRICE, "CHI": 2}  # worth 20
    acct = await stocks.account(db, 1)
    assert acct.cash == 0 and acct.worth(crashed) == 20
    recovered = await stocks.account(db, 1)
    assert recovered.worth(PRICE) == 100


async def test_selling_out_at_a_loss_is_not_topped_up(db):
    await stocks.buy(db, 1, "CHI", 10, PRICE)  # cash 0
    crashed = {**PRICE, "CHI": 2}
    sold, acct = await stocks.sell(db, 1, "CHI", None, crashed)  # back to 20 cash
    assert sold == 10 and acct.cash == 20 and acct.holdings == {}
    assert (await stocks.account(db, 1)).cash == 20  # no floor any more


async def test_partial_sell(db):
    await stocks.buy(db, 1, "CHI", 10, PRICE)
    crashed = {**PRICE, "CHI": 2}
    _, acct = await stocks.sell(db, 1, "CHI", 5, crashed)
    assert acct.cash == 10 and acct.holdings == {"CHI": 5}


# 9:00 MST on 2027-01-10 (16:00 UTC)
PAYDAY = datetime(2027, 1, 10, 16, tzinfo=UTC)


async def test_daily_income_pays_every_present_account_once_a_day(db):
    await stocks.account(db, 1)
    await stocks.adjust_cash(db, 2, -1_000)  # broke: 0 cash
    await stocks.account(db, 3)
    await db.execute("INSERT INTO user_profile (user_id, left_at) VALUES (3, ?)", (T0.isoformat(),))
    assert await stocks.pay_income(db, PAYDAY - timedelta(minutes=1)) == [(date(2027, 1, 9), 2)]
    assert await stocks.pay_income(db, PAYDAY - timedelta(seconds=1)) == []  # paid already
    assert await stocks.pay_income(db, PAYDAY) == [(date(2027, 1, 10), 2)]
    assert await stocks.pay_income(db, PAYDAY + timedelta(hours=23)) == []
    income = 2 * market.DAILY_INCOME
    assert (await stocks.account(db, 1)).cash == market.STARTING + income
    assert (await stocks.account(db, 2)).cash == income
    assert (await stocks.account(db, 3)).cash == market.STARTING  # left the server


async def test_daily_income_catches_up_days_missed_while_offline(db):
    await stocks.account(db, 1)
    assert await stocks.pay_income(db, PAYDAY) == [(date(2027, 1, 10), 1)]
    paid = await stocks.pay_income(db, PAYDAY + timedelta(days=3))
    assert [day for day, _ in paid] == [date(2027, 1, 11), date(2027, 1, 12), date(2027, 1, 13)]
    assert (await stocks.account(db, 1)).cash == market.STARTING + 4 * market.DAILY_INCOME


async def test_concurrent_income_pays_a_day_once(db):
    await stocks.account(db, 1)
    await asyncio.gather(*(stocks.pay_income(db, PAYDAY) for _ in range(3)))
    assert (await stocks.account(db, 1)).cash == market.STARTING + market.DAILY_INCOME


async def test_prices_are_recorded_only_when_they_change(db):
    assert await stocks.record_prices(db, PRICE, T0) == ["CHI", "TOR"]
    assert await stocks.record_prices(db, PRICE, T0 + timedelta(hours=1)) == []
    assert await stocks.record_prices(db, {"CHI": 11, "TOR": 3}, T0 + timedelta(hours=2)) == ["CHI"]
    assert await stocks.latest_prices(db) == {"CHI": 11, "TOR": 3}
    assert [p for _, p in await stocks.history(db, "CHI")] == [10, 11]
    everyone = await stocks.histories(db)
    assert everyone == {t: await stocks.history(db, t) for t in ("CHI", "TOR")}


async def test_leaderboard_by_net_worth(db):
    await stocks.buy(db, 1, "CHI", 5, PRICE)
    await stocks.account(db, 2)
    board = await stocks.leaderboard(db, {**PRICE, "CHI": 30})
    assert board == [(1, 50 + 150), (2, 100)]


async def test_backfill_goes_before_recorded_history(db):
    now = T0 + timedelta(days=10)
    await stocks.record_prices(db, {"CHI": 12, "TOR": 3}, now)
    days = [
        (T0, {"CHI": 8, "TOR": 3}),
        (T0 + timedelta(days=1), {"CHI": 8, "TOR": 3}),  # no change: not stored
        (T0 + timedelta(days=2), {"CHI": 10, "TOR": 3}),
        (now + timedelta(days=1), {"CHI": 99, "TOR": 99}),  # not before the history: ignored
    ]
    added = await stocks.backfill(db, days)
    assert [p for _, p in await stocks.history(db, "CHI")] == [8, 10, 12]
    # TOR never changed: its old 3 is kept and the equal recorded 3 is dropped
    assert await stocks.history(db, "TOR") == [(T0, 3)]
    assert added == 3
    assert await stocks.latest_prices(db) == {"CHI": 12, "TOR": 3}


async def test_concurrent_buys_never_spend_more_than_the_cash(db):
    results = await asyncio.gather(
        *(stocks.buy(db, 1, "CHI", 6, PRICE) for _ in range(3)), return_exceptions=True
    )
    assert sum(isinstance(r, TradeError) for r in results) == 2
    acct = await stocks.account(db, 1)
    assert acct.cash == 40 and acct.holdings == {"CHI": 6}


async def test_concurrent_sells_sell_each_share_once(db):
    await stocks.buy(db, 1, "CHI", 4, PRICE)  # cash 60
    results = await asyncio.gather(
        *(stocks.sell(db, 1, "CHI", None, PRICE) for _ in range(3)), return_exceptions=True
    )
    sold = [r for r in results if not isinstance(r, BaseException)]
    assert len(sold) == 1 and sold[0][0] == 4
    assert all(isinstance(r, TradeError) for r in results if r not in sold)
    acct = await stocks.account(db, 1)
    assert acct.cash == 100 and acct.holdings == {}
    rows = await db.fetchall("SELECT shares FROM stock_trades WHERE user_id = 1 ORDER BY id")
    assert [r["shares"] for r in rows] == [4, -4]


async def test_adjust_cash_adds_and_takes_away_never_below_zero(db):
    assert await stocks.adjust_cash(db, 1, 250) == (250, market.STARTING + 250)  # opens it
    assert await stocks.adjust_cash(db, 1, -50) == (-50, market.STARTING + 200)
    assert await stocks.adjust_cash(db, 1, -1_000) == (-(market.STARTING + 200), 0)
    assert (await stocks.account(db, 1)).cash == 0  # stays broke: no floor
    assert await stocks.adjust_cash(db, 1, 5) == (5, 5)


async def test_income_and_grants_are_logged_for_the_wallet_history(db):
    await stocks.account(db, 1)
    await stocks.pay_income(db, PAYDAY)
    await stocks.adjust_cash(db, 1, -30)
    await stocks.adjust_cash(db, 1, 0)  # no change: not logged
    rows = await db.fetchall("SELECT team, shares, price FROM stock_trades WHERE user_id = 1")
    assert [(r["team"], r["shares"], r["price"]) for r in rows] == [
        (None, 0, market.DAILY_INCOME),
        (None, 0, -30),
    ]


async def test_changes_since_list_trades_grants_and_bets_after_a_moment(db):
    await stocks.account(db, 1)
    before = datetime.now(UTC)
    await stocks.buy(db, 1, "CHI", 2, PRICE)
    await stocks.adjust_cash(db, 1, 5)
    await db.execute(
        "INSERT INTO parlays (user_id, stake, odds_milli, potential_payout, status, payout, "
        "placed_at, settled_at) VALUES (1, 10, 2000, 20, 'won', 20, ?, ?)",
        ((before - timedelta(days=1)).isoformat(), (before + timedelta(hours=1)).isoformat()),
    )
    changes = sorted(await stocks.changes_since(db, 1, before), key=lambda c: c.at)
    assert [(c.cash, c.team, c.shares, c.open_stakes) for c in changes] == [
        (-20, "CHI", 2, 0),
        (5, None, 0, 0),
        (20, None, 0, -10),  # placed before `before`: only its settling counts
    ]
    assert await stocks.created_at(db, 1) is not None
    assert await stocks.created_at(db, 2) is None
