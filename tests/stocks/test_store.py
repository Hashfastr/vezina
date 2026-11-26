from datetime import UTC, datetime, timedelta

import pytest

from vezina.stocks import market
from vezina.stocks import store as stocks
from vezina.stocks.store import TradeError

PRICE = {"CHI": 10, "TOR": 3}
T0 = datetime(2026, 11, 1, tzinfo=UTC)


async def test_new_accounts_start_with_one_hundred(db):
    acct = await stocks.account(db, 1, PRICE)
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


async def test_floor_tops_up_after_a_crash(db):
    await stocks.buy(db, 1, "CHI", 10, PRICE)  # all-in: cash 0, worth 100
    crashed = {**PRICE, "CHI": 2}  # worth 20
    assert await stocks.apply_floor_all(db, crashed) == 1
    acct = await stocks.account(db, 1, crashed)
    assert acct.cash == 80 and acct.worth(crashed) == market.FLOOR
    rows = await db.fetchall("SELECT team, price FROM stock_trades WHERE shares = 0")
    assert [(r["team"], r["price"]) for r in rows] == [(None, 80)]  # the top-up is logged


async def test_floor_tops_up_only_the_accounts_under_it(db):
    await stocks.buy(db, 1, "CHI", 10, PRICE)  # cash 0
    await stocks.buy(db, 2, "CHI", 5, PRICE)  # cash 50
    await stocks.account(db, 3, PRICE)  # cash 100, no shares
    crashed = {**PRICE, "CHI": 2}  # worth 20, 60 and 100
    assert await stocks.apply_floor_all(db, crashed) == 2
    rows = await db.fetchall("SELECT user_id, cash FROM stock_accounts ORDER BY user_id")
    assert [(r["user_id"], r["cash"]) for r in rows] == [(1, 80), (2, 90), (3, 100)]
    assert await stocks.apply_floor_all(db, crashed) == 0  # all at the floor now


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
    await stocks.account(db, 2, PRICE)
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
