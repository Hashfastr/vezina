import dataclasses
from datetime import UTC, datetime, timedelta

from vezina.nhl.models import GameClock, PlayByPlay, parse_standings
from vezina.stocks import market

NOW = datetime(2026, 11, 24, 1, tzinfo=UTC)


def test_price_is_points_over_average_shifted_to_one(nhl_fixture):
    rows = parse_standings(nhl_fixture("standings"))
    price = market.prices(rows)
    lowest = min(r.points for r in rows)
    assert min(price.values()) == 1
    for r in rows:
        assert price[r.abbrev] == r.points - lowest + 1  # the average cancels out
    assert market.prices([]) == {}


def test_floor_tops_up_to_one_hundred():
    price = {"CHI": 5, "TOR": 2}
    assert market.net_worth(10, {"CHI": 3, "TOR": 4}, price) == 33
    assert market.top_up(10, {"CHI": 3, "TOR": 4}, price) == 67
    assert market.top_up(100, {}, price) == 0
    assert market.top_up(0, {"CHI": 30}, price) == 0  # worth 150


def pbp(nhl_fixture, state="LIVE", **clock):
    feed = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    base = {"period": 2, "period_type": "REG", "time_remaining": "12:00", "running": True}
    return dataclasses.replace(
        feed, state=state, clock=GameClock(**{**base, "in_intermission": False, **clock})
    )


def test_trading_pauses_only_while_the_puck_is_in_play(nhl_fixture):
    closed = market.closed_reason
    assert closed(None, NOW) is None  # no game
    assert closed(market.GameNow(False, None, None), NOW) is None  # before puck drop
    pre = dataclasses.replace(pbp(nhl_fixture), state="PRE")
    assert closed(market.GameNow(True, None, pre), NOW) is None
    assert "in play" in (closed(market.GameNow(True, None, pbp(nhl_fixture)), NOW) or "")
    intermission = pbp(nhl_fixture, in_intermission=True)
    assert closed(market.GameNow(True, None, intermission), NOW) is None


def test_after_the_final_trading_waits_for_the_standings(nhl_fixture):
    final_at = NOW - timedelta(minutes=5)
    over = market.GameNow(True, final_at, None)
    assert "standings" in (market.closed_reason(over, NOW - timedelta(minutes=10)) or "")
    assert market.closed_reason(over, None) is not None
    assert market.closed_reason(over, NOW) is None  # prices followed the standings since
    just_ended = market.GameNow(True, None, pbp(nhl_fixture, state="OFF"))
    assert market.closed_reason(just_ended, NOW) is not None
