import dataclasses
from datetime import UTC, date, datetime, timedelta

from vezina.games.store import GameRow
from vezina.nhl.models import GameClock, PlayByPlay, parse_standings
from vezina.stocks import market

START = datetime(2026, 11, 24, 1, tzinfo=UTC)


def test_price_is_points_over_average_shifted_to_one(nhl_fixture):
    rows = parse_standings(nhl_fixture("standings"))
    price = market.prices(rows)
    lowest = min(r.points for r in rows)
    assert min(price.values()) == 1
    for r in rows:
        assert price[r.abbrev] == r.points - lowest + 1  # the average cancels out
    assert market.prices([]) == {}


def test_net_worth_counts_shares_and_open_bets_at_cost():
    assert market.net_worth(10, {"CHI": 3, "TOR": 4}, {"CHI": 5, "TOR": 2}) == 33
    assert market.net_worth(10, {"CHI": 3}, {"CHI": 5}, open_stakes=30) == 55


def test_payday_is_the_last_day_whose_9am_mountain_has_come():
    # winter: Mountain Standard Time is UTC-7, so 9:00 MST is 16:00 UTC
    assert market.payday(datetime(2027, 1, 10, 15, 59, tzinfo=UTC)) == date(2027, 1, 9)
    assert market.payday(datetime(2027, 1, 10, 16, 0, tzinfo=UTC)) == date(2027, 1, 10)
    # summer: Mountain Daylight Time is UTC-6, so 9:00 MDT is 15:00 UTC
    assert market.payday(datetime(2027, 7, 10, 14, 59, tzinfo=UTC)) == date(2027, 7, 9)
    assert market.payday(datetime(2027, 7, 10, 15, 0, tzinfo=UTC)) == date(2027, 7, 10)
    # past midnight UTC it is still the evening before in Mountain time
    assert market.payday(datetime(2027, 1, 11, 3, tzinfo=UTC)) == date(2027, 1, 10)


def test_paydays_catch_up_missed_days_but_never_back_pay_the_first():
    now = datetime(2027, 1, 10, 16, tzinfo=UTC)  # 9:00 MST on the 10th
    assert market.paydays(None, now) == [date(2027, 1, 10)]
    assert market.paydays(date(2027, 1, 10), now) == []
    assert market.paydays(date(2027, 1, 7), now) == [
        date(2027, 1, 8),
        date(2027, 1, 9),
        date(2027, 1, 10),
    ]


def pbp(nhl_fixture, state="LIVE", **clock):
    feed = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    base = {"period": 2, "period_type": "REG", "time_remaining": "12:00", "running": True}
    return dataclasses.replace(
        feed, state=state, clock=GameClock(**{**base, "in_intermission": False, **clock})
    )


def test_trading_pauses_from_puck_drop_intermissions_included(nhl_fixture):
    closed = market.closed_reason
    assert closed(market.GameNow(False, False, None)) is None  # no feed yet
    pre = dataclasses.replace(pbp(nhl_fixture), state="PRE")
    assert closed(market.GameNow(False, False, pre)) is None  # before puck drop
    assert "game is on" in (closed(market.GameNow(False, False, pbp(nhl_fixture))) or "")
    intermission = pbp(nhl_fixture, in_intermission=True)  # the score so far is known
    assert "game is on" in (closed(market.GameNow(False, False, intermission)) or "")


def test_floor_teams_are_those_at_price_one():
    assert market.floor_teams({"CHI": 1, "SJS": 1, "TOR": 9}) == {"CHI", "SJS"}
    assert market.floor_teams({}) == set()


def test_after_the_final_trading_waits_for_the_standings(nhl_fixture):
    assert "standings" in (market.closed_reason(market.GameNow(True, False, None)) or "")
    assert market.closed_reason(market.GameNow(True, True, None)) is None  # counted
    just_ended = pbp(nhl_fixture, state="OFF")  # the feed says final before the bot does
    assert market.closed_reason(market.GameNow(False, False, just_ended)) is not None
    assert market.closed_reason(market.GameNow(False, True, just_ended)) is None


def test_note_pregame_takes_the_lower_count_from_standings_seen_before_puck_drop():
    row = GameRow(9, "CHI", "MIN", START, "live", None, None, None, -1, None)
    seen = START - timedelta(hours=1)
    old_season, new_season = {"CHI": 82, "MIN": 82}, {"CHI": 0, "MIN": 0}
    # a new season: last season's counts are higher, the game is still in progress
    assert market.note_pregame({}, [row], old_season, new_season, seen) == {"9": new_season}
    # counted already (restart): the snapshot's lower counts
    counted = {"CHI": 21, "MIN": 25}
    snapshot = {"CHI": 20, "MIN": 24}
    assert market.note_pregame({}, [row], snapshot, counted, seen) == {"9": snapshot}
    # no time (a value from an older version) or too old: the fresh counts, as before
    assert market.note_pregame({}, [row], snapshot, counted) == {"9": counted}
    too_old = START - market.SNAPSHOT_TRUSTED - timedelta(seconds=1)
    assert market.note_pregame({}, [row], snapshot, counted, too_old) == {"9": counted}
    # a team missing from the snapshot keeps its fresh count
    assert market.note_pregame({}, [row], {"CHI": 20}, counted, seen) == {
        "9": {"CHI": 20, "MIN": 25}
    }
