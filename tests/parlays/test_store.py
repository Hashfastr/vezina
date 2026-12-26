import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from vezina import privacy
from vezina.parlays import rules
from vezina.parlays import store as parlays
from vezina.parlays.rules import (
    LOST,
    MONEYLINE,
    OPEN,
    OVER,
    PUSH,
    TOTAL,
    VOID,
    WON,
    Leg,
    Selection,
    Slip,
)
from vezina.parlays.store import BetError
from vezina.stocks import market
from vezina.stocks import store as stocks

NOW = datetime(2026, 12, 26, 18, tzinfo=UTC)
PRICE = {"CHI": 10, "TOR": 3}


def leg(game_id: int = 1, odds_milli: int = 2000, selection: Selection | None = None) -> Leg:
    return Leg(
        game_id=game_id,
        away="BOS",
        home="TOR",
        start=NOW + timedelta(hours=2),
        selection=selection or Selection(MONEYLINE, "TOR"),
        odds_milli=odds_milli,
        bookmaker="draftkings",
        priced_at=NOW - timedelta(minutes=5),
        provider="theoddsapi",
        event_id=f"ev{game_id}",
    )


async def place(db, user_id=1, stake=10, *legs: Leg, max_open=10, max_payout=0):
    await stocks.account(db, user_id)  # the cog opens the account first
    return await parlays.place(
        db,
        user_id,
        Slip(legs or (leg(),), stake),
        max_open=max_open,
        max_payout=max_payout,
        at=NOW,
    )


async def cash(db, user_id=1) -> int:
    row = await db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = ?", (user_id,))
    return row["cash"]


async def grade_all(db, parlay_id, *grades):
    for n, grade in enumerate(grades, 1):
        if grade is not None:
            await parlays.grade_leg(db, parlay_id, n, grade, at=NOW)


# ---- placing ----------------------------------------------------------------


async def test_place_debits_once_and_records_the_locked_legs(db):
    total = Selection(TOTAL, OVER, 6.5)
    bet = await place(db, 1, 40, leg(1, 1909), leg(2, 2500, total))
    assert await cash(db) == market.STARTING - 40
    assert (bet.user_id, bet.stake, bet.status, bet.payout, bet.kind) == (
        1,
        40,
        OPEN,
        None,
        "2-leg parlay",
    )
    assert bet.odds_milli == rules.combined_odds([1909, 2500]) == 4772
    assert bet.potential_payout == rules.payout(40, [1909, 2500]) == 190
    assert bet.placed_at == NOW
    assert [p.leg for p in bet.legs] == [leg(1, 1909), leg(2, 2500, total)]
    assert [(p.leg_no, p.grade) for p in bet.legs] == [(1, None), (2, None)]
    assert await parlays.get(db, bet.id) == bet


async def test_a_single_is_a_one_leg_slip(db):
    bet = await place(db, 1, 10, leg(1, 1909))
    assert bet.kind == "Single" and bet.potential_payout == 19


async def test_max_payout_caps_the_potential_payout(db):
    bet = await place(db, 1, 50, leg(1, 3000), leg(2, 3000), max_payout=200)
    assert bet.potential_payout == 200


async def test_an_overdraft_is_refused_and_nothing_is_recorded(db):
    with pytest.raises(BetError, match="You have 100 points in cash"):
        await place(db, 1, 101)
    assert await cash(db) == 100
    assert await db.fetchall("SELECT * FROM parlays") == []
    assert await db.fetchall("SELECT * FROM parlay_legs") == []


async def test_no_account_is_refused(db):
    with pytest.raises(BetError, match="You have 0 points"):
        await parlays.place(db, 7, Slip((leg(),), 5), max_open=10)


async def test_concurrent_places_never_spend_more_than_the_cash(db):
    await stocks.account(db, 1)
    results = await asyncio.gather(
        *(parlays.place(db, 1, Slip((leg(g),), 30), max_open=10) for g in range(1, 6)),
        return_exceptions=True,
    )
    placed = [r for r in results if not isinstance(r, BaseException)]
    assert len(placed) == 3 and all(isinstance(r, BetError) for r in results if r not in placed)
    assert await cash(db) == 10


async def test_the_open_limit_is_checked_when_placing(db):
    await place(db, 1, 5, max_open=2)
    await place(db, 1, 5, max_open=2)
    with pytest.raises(BetError, match="already have 2 open bets"):
        await place(db, 1, 5, max_open=2)
    assert await cash(db) == 90


async def test_set_message(db):
    bet = await place(db)
    await parlays.set_message(db, bet.id, 11, 22)
    assert (await parlays.get(db, bet.id)).message == "11:22"  # type: ignore[union-attr]


# ---- grading and settling ---------------------------------------------------


async def test_settling_twice_pays_once(db):
    bet = await place(db, 1, 10, leg(1, 1909), leg(2, 2500))
    await grade_all(db, bet.id, WON, WON)
    settled = await parlays.settle(db, bet.id, at=NOW)
    assert settled is not None and (settled.status, settled.payout) == (WON, 47)
    assert settled.settled_at == NOW
    assert await parlays.settle(db, bet.id) is None
    assert await cash(db) == 90 + 47


async def test_concurrent_settles_pay_once(db):
    bet = await place(db, 1, 10, leg(1, 3000))
    await grade_all(db, bet.id, WON)
    results = await asyncio.gather(*(parlays.settle(db, bet.id) for _ in range(5)))
    assert len([r for r in results if r is not None]) == 1
    assert await cash(db) == 90 + 30


async def test_settle_leaves_a_pending_bet_open(db):
    bet = await place(db, 1, 10, leg(1), leg(2))
    await grade_all(db, bet.id, WON)
    assert await parlays.settle(db, bet.id) is None
    assert (await parlays.get(db, bet.id)).status == OPEN  # type: ignore[union-attr]


async def test_a_lost_leg_settles_at_once_and_pays_nothing(db):
    bet = await place(db, 1, 10, leg(1), leg(2))
    await grade_all(db, bet.id, None, LOST)
    assert await parlays.ready_to_settle(db) == [bet.id]
    settled = await parlays.settle(db, bet.id)
    assert settled is not None and (settled.status, settled.payout) == (LOST, 0)
    assert await cash(db) == 90
    # its pending leg still gets graded later (shown on the slip)
    assert [p.leg_no for p in await parlays.pending_legs(db, 1)] == [1]
    assert await parlays.grade_leg(db, bet.id, 1, WON)


async def test_push_legs_drop_out_and_all_push_refunds(db):
    bet = await place(db, 1, 10, leg(1, 1909), leg(2, 2500))
    await grade_all(db, bet.id, PUSH, WON)
    settled = await parlays.settle(db, bet.id)
    assert settled is not None and (settled.status, settled.payout) == (WON, 25)
    refund = await place(db, 1, 10, leg(3), leg(4))
    await grade_all(db, refund.id, PUSH, VOID)
    settled = await parlays.settle(db, refund.id)
    assert settled is not None and (settled.status, settled.payout) == (VOID, 10)
    assert await cash(db) == 100 - 10 + 25 - 10 + 10


async def test_settlement_never_pays_over_the_locked_cap(db):
    bet = await place(db, 1, 50, leg(1, 3000), leg(2, 3000), max_payout=200)
    await grade_all(db, bet.id, WON, WON)
    settled = await parlays.settle(db, bet.id)
    assert settled is not None and settled.payout == 200


async def test_grade_leg_grades_once(db):
    bet = await place(db)
    assert await parlays.grade_leg(db, bet.id, 1, WON)
    assert not await parlays.grade_leg(db, bet.id, 1, LOST)
    with pytest.raises(ValueError):
        await parlays.grade_leg(db, bet.id, 1, "maybe")


async def test_pending_games_and_legs(db):
    early = leg(1)
    late = Leg(**{**early.__dict__, "game_id": 2, "start": NOW + timedelta(days=1)})
    bet = await place(db, 1, 10, early, late)
    assert await parlays.pending_games(db, NOW + timedelta(hours=3)) == [1]
    assert await parlays.pending_games(db, NOW + timedelta(days=2)) == [1, 2]
    [pending] = await parlays.pending_legs(db, 1)
    assert (pending.parlay_id, pending.leg_no, pending.leg) == (bet.id, 1, early)
    await grade_all(db, bet.id, WON)
    assert await parlays.pending_games(db, NOW + timedelta(days=2)) == [2]
    assert await parlays.ready_to_settle(db) == []
    await grade_all(db, bet.id, None, WON)
    assert await parlays.ready_to_settle(db) == [bet.id]  # e.g. a crash before settle


async def test_place_refuses_a_payout_past_the_ceiling(db):
    huge = [leg(g, 100_000_000) for g in range(1, 4)]  # 100,000.0 each
    with pytest.raises(BetError, match="could pay more than"):
        await place(db, 1, 100, *huge)
    assert await cash(db) == market.STARTING  # nothing debited
    capped = await place(db, 1, 100, *huge, max_payout=10_000)
    assert capped.potential_payout == 10_000


# ---- moderator voids --------------------------------------------------------


async def test_void_refunds_the_stake_once(db):
    bet = await place(db, 1, 30)
    voided = await parlays.void(db, bet.id, "palpable odds error", at=NOW)
    assert (voided.status, voided.payout, voided.void_reason) == (VOID, 30, "palpable odds error")
    assert await cash(db) == 100
    with pytest.raises(BetError, match="already settled"):
        await parlays.void(db, bet.id, "again")
    assert await cash(db) == 100
    with pytest.raises(BetError, match="no bet #999"):
        await parlays.void(db, 999, "x")


async def test_voiding_a_leg_drops_it_and_may_settle_the_bet(db):
    bet = await place(db, 1, 10, leg(1, 1909), leg(2, 2500))
    await grade_all(db, bet.id, WON)
    after = await parlays.void(db, bet.id, "bug", leg_no=2)
    assert (after.status, after.payout) == (WON, 19)  # reduced to a single
    assert after.legs[1].grade == VOID and after.legs[1].void_reason == "bug"
    assert await cash(db) == 90 + 19
    other = await place(db, 1, 10, leg(3), leg(4))
    with pytest.raises(BetError, match="no leg 3"):
        await parlays.void(db, other.id, "x", leg_no=3)
    still = await parlays.void(db, other.id, "x", leg_no=1)
    assert still.status == OPEN
    with pytest.raises(BetError, match=r"already graded \(void\)"):
        await parlays.void(db, other.id, "x", leg_no=1)
    await grade_all(db, other.id, None, WON)  # leg 2 graded: it can't be voided any more
    with pytest.raises(BetError, match="already settled"):  # ... and the bet is decided
        await parlays.void(db, other.id, "x", leg_no=2)


async def test_void_cant_overturn_a_lost_leg_settling_was_interrupted_before(db):
    """A crash between grade_leg and settle leaves a decided bet open: a void
    settles it as lost instead of refunding it or turning it into a win."""
    whole = await place(db, 1, 10, leg(1), leg(2))
    one_leg = await place(db, 1, 10, leg(3), leg(4))
    await grade_all(db, whole.id, LOST)
    await grade_all(db, one_leg.id, LOST, WON)
    assert await cash(db) == market.STARTING - 20
    with pytest.raises(BetError, match=r"already settled \(lost\)"):
        await parlays.void(db, whole.id, "palpable")
    with pytest.raises(BetError, match=r"already settled \(lost\)"):
        await parlays.void(db, one_leg.id, "palpable", leg_no=1)
    for bet in whole, one_leg:
        settled = await parlays.get(db, bet.id)
        assert settled is not None and (settled.status, settled.payout) == (LOST, 0)
    assert await cash(db) == market.STARTING - 20  # nothing refunded or paid


# ---- member queries ---------------------------------------------------------


async def test_open_history_and_stats(db):
    won = await place(db, 1, 10, leg(1, 3000))
    lost = await place(db, 1, 20, leg(2))
    pushed = await place(db, 1, 5, leg(3))
    still_open = await place(db, 1, 7, leg(4))
    await place(db, 2, 50, leg(1))  # someone else's
    await grade_all(db, won.id, WON)
    await grade_all(db, lost.id, LOST)
    await grade_all(db, pushed.id, PUSH)
    for bet in (won, lost, pushed):
        await parlays.settle(db, bet.id)
    assert [p.id for p in await parlays.open_for(db, 1)] == [still_open.id]
    assert await parlays.open_stakes(db, 1) == 7
    assert await parlays.open_stakes_by_user(db) == {1: 7, 2: 50}
    assert [p.id for p in await parlays.history(db, 1)] == [pushed.id, lost.id, won.id]
    assert await parlays.history(db, 1, page=1) == []
    record = await parlays.stats(db, 1)
    assert (record.won, record.lost, record.pushed) == (1, 1, 1)
    assert (record.staked, record.returned, record.profit) == (35, 35, 0)
    assert record.best is not None and record.best.id == won.id


async def test_history_pages(db):
    for g in range(parlays.HISTORY_PAGE + 2):
        bet = await place(db, 1, 1, leg(g))
        await grade_all(db, bet.id, LOST)
        await parlays.settle(db, bet.id)
    assert len(await parlays.history(db, 1)) == parlays.HISTORY_PAGE
    assert len(await parlays.history(db, 1, page=1)) == 2


async def test_stats_without_bets(db):
    record = await parlays.stats(db, 1)
    assert (record.won, record.lost, record.pushed, record.profit, record.best) == (
        0,
        0,
        0,
        0,
        None,
    )


async def test_leaderboard_by_profit_without_departed_members(db):
    for user, stake, grade in ((1, 10, WON), (2, 10, LOST), (3, 50, WON)):
        bet = await place(db, user, stake, leg(1, 2000))
        await grade_all(db, bet.id, grade)
        await parlays.settle(db, bet.id)
    await place(db, 4, 10)  # open bets don't count
    assert await parlays.leaderboard(db) == [(3, 50), (1, 10), (2, -10)]
    await db.execute(
        "INSERT INTO user_profile (user_id, left_at) VALUES (3, ?)", ("2026-01-01T00:00:00+00:00",)
    )
    assert await parlays.leaderboard(db) == [(1, 10), (2, -10)]


# ---- the stocks wallet ------------------------------------------------------


async def test_an_open_bet_blocks_the_floor_top_up(db):
    bet = await place(db, 1, 100)  # all in
    acct = await stocks.account(db, 1)
    assert (acct.cash, acct.open_stakes) == (0, 100)  # no top-up while it is open
    await grade_all(db, bet.id, LOST)
    await parlays.settle(db, bet.id)
    acct = await stocks.account(db, 1)
    assert (acct.cash, acct.open_stakes) == (market.FLOOR, 0)  # lost: a fresh start


async def test_a_lost_bet_with_another_still_open_is_not_topped_up(db):
    first = await place(db, 1, 95, leg(1))
    await place(db, 1, 5, leg(2))
    await grade_all(db, first.id, LOST)
    await parlays.settle(db, first.id)
    assert (await stocks.account(db, 1)).cash == 0


async def test_shares_still_block_the_top_up_after_a_lost_bet(db):
    await stocks.buy(db, 1, "CHI", 1, PRICE)
    bet = await place(db, 1, 90)
    await grade_all(db, bet.id, LOST)
    await parlays.settle(db, bet.id)
    acct = await stocks.account(db, 1)
    assert (acct.cash, acct.holdings) == (0, {"CHI": 1})


async def test_net_worth_and_the_stocks_leaderboard_count_open_stakes(db):
    await stocks.buy(db, 1, "CHI", 2, PRICE)  # 80 cash + 20 in shares
    await place(db, 1, 30)
    await stocks.account(db, 2)
    acct = await stocks.account(db, 1)
    assert (acct.cash, acct.worth(PRICE)) == (50, 100)  # stake counted at cost
    assert await stocks.leaderboard(db, PRICE) == [(1, 100), (2, 100)]
    await place(db, 2, 100)
    assert await stocks.leaderboard(db, PRICE) == [(1, 100), (2, 100)]


async def test_departed_members_bets_are_purged(db):
    await db.execute("INSERT INTO user_profile (user_id) VALUES (1), (2)")
    settled = await place(db, 1, 10, leg(1), leg(2))
    await grade_all(db, settled.id, LOST)
    await parlays.settle(db, settled.id)
    await place(db, 1, 10, leg(3))  # still open
    stays = await place(db, 2, 10, leg(1))
    await db.execute(
        "UPDATE user_profile SET left_at = ? WHERE user_id = 1", ("2026-01-01T00:00:00+00:00",)
    )
    assert await privacy.purge_departed(db, datetime(2026, 6, 1, tzinfo=UTC)) == 1
    assert [r["id"] for r in await db.fetchall("SELECT id FROM parlays")] == [stays.id]
    legs = await db.fetchall("SELECT parlay_id FROM parlay_legs")
    assert [r["parlay_id"] for r in legs] == [stays.id]


# ---- player props (vezina-bra) ------------------------------------------------


async def test_a_prop_leg_round_trips_with_its_player(db):
    prop = Selection(rules.POINTS, OVER, 1.5, 8479318, "Auston Matthews")
    placed = await place(db, 1, 10, leg(1, 1950, prop), leg(2))
    got = await parlays.get(db, placed.id)
    assert got is not None
    first, second = (p.leg.selection for p in got.legs)
    assert first == prop and first.player == "Auston Matthews"
    assert second == Selection(MONEYLINE, "TOR") and second.player_id is None
    assert second.player == ""  # a game market has no player


async def add_leg(db, market: str, side: str, point: float | None, player_id: int | None):
    """A 4th leg on bet 1, straight into parlay_legs (the table's own checks)."""
    await db.execute(
        "INSERT INTO parlay_legs (parlay_id, leg_no, nhl_game_id, away, home, provider, "
        "event_id, market, side, point, player_id, odds_milli, bookmaker, priced_at, "
        "start_utc) VALUES (1, 4, 14, 'BOS', 'TOR', 'nhl', '14', ?, ?, ?, ?, 1909, 'dk', ?, ?)",
        (market, side, point, player_id, NOW.isoformat(), NOW.isoformat()),
    )


async def test_the_props_migration_keeps_every_bet(tmp_path, monkeypatch):
    """061 copies parlay_legs to allow the prop markets: bets placed before it
    keep every leg, grade and reason, the cascade and the pending-leg index;
    the table refuses a prop without its player and a game market with one."""
    import sqlite3

    import vezina.db as dbmod
    from vezina.db import Database

    real = dbmod._migrations()
    monkeypatch.setattr(dbmod, "_migrations", lambda files=None: [m for m in real if m[0] < 61])
    db = await Database.open(str(tmp_path / "v.sqlite3"))
    try:
        at = NOW.isoformat()
        await db.execute(
            "INSERT INTO parlays (id, user_id, stake, odds_milli, potential_payout, status, "
            "placed_at) VALUES (1, 7, 10, 3818, 38, 'open', ?)",
            (at,),
        )
        await db.executemany(
            "INSERT INTO parlay_legs (parlay_id, leg_no, nhl_game_id, away, home, provider, "
            "event_id, market, side, point, odds_milli, bookmaker, priced_at, start_utc, grade, "
            "graded_at, void_reason) VALUES (1, ?, ?, 'BOS', 'TOR', 'nhl', ?, ?, ?, ?, 1909, "
            "'dk', ?, ?, ?, ?, ?)",
            [
                (1, 11, "11", MONEYLINE, "TOR", None, at, at, WON, at, None),
                (2, 12, "12", TOTAL, OVER, 6.5, at, at, VOID, at, "a palpable error"),
                (3, 13, "13", MONEYLINE, "BOS", None, at, at, None, None, None),
            ],
        )
        monkeypatch.undo()
        assert await db.migrate() == real[-1][0]
        got = await parlays.get(db, 1)
        assert got is not None and got.status == OPEN
        assert [(p.leg.game_id, p.leg.selection, p.grade, p.void_reason) for p in got.legs] == [
            (11, Selection(MONEYLINE, "TOR"), WON, None),
            (12, Selection(TOTAL, OVER, 6.5), VOID, "a palpable error"),
            (13, Selection(MONEYLINE, "BOS"), None, None),
        ]
        assert await parlays.pending_games(db, NOW + timedelta(days=1)) == [13]
        plan = await db.fetchall(
            "EXPLAIN QUERY PLAN SELECT * FROM parlay_legs WHERE nhl_game_id = 13 AND grade IS NULL"
        )
        assert any("parlay_legs_ungraded" in r["detail"] for r in plan)
        with pytest.raises(sqlite3.IntegrityError):  # a prop without its player
            await add_leg(db, rules.POINTS, OVER, 1.5, None)
        with pytest.raises(sqlite3.IntegrityError):  # a game market with a player
            await add_leg(db, MONEYLINE, "TOR", None, 8479318)
        with pytest.raises(sqlite3.IntegrityError):  # not a market
            await add_leg(db, "props", OVER, 1.5, 8479318)
        await add_leg(db, rules.SAVES, OVER, 25.5, 8475683)  # a prop with its player
        await db.execute("DELETE FROM parlays WHERE id = 1")
        assert await db.fetchone("SELECT 1 FROM parlay_legs") is None  # the cascade
        assert await db.fetchall("PRAGMA foreign_key_check") == []
    finally:
        await db.close()
