import dataclasses

from vezina.nhl.models import GameClock, PlayByPlay, parse_standings
from vezina.stocks import market


def test_price_is_points_over_average_shifted_to_one(nhl_fixture):
    rows = parse_standings(nhl_fixture("standings"))
    price = market.prices(rows)
    lowest = min(r.points for r in rows)
    assert min(price.values()) == 1
    for r in rows:
        assert price[r.abbrev] == r.points - lowest + 1  # the average cancels out
    assert market.prices([]) == {}


def test_floor_tops_up_only_accounts_without_shares():
    price = {"CHI": 5, "TOR": 2}
    assert market.net_worth(10, {"CHI": 3, "TOR": 4}, price) == 33
    assert market.top_up(10, {"CHI": 3, "TOR": 4}) == 0  # holding shares: their risk
    assert market.top_up(10, {}) == 90  # sold out at a loss: back to 100
    assert market.top_up(10, {"CHI": 0}) == 90
    assert market.top_up(100, {}) == 0
    assert market.top_up(250, {}) == 0


def pbp(nhl_fixture, state="LIVE", **clock):
    feed = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    base = {"period": 2, "period_type": "REG", "time_remaining": "12:00", "running": True}
    return dataclasses.replace(
        feed, state=state, clock=GameClock(**{**base, "in_intermission": False, **clock})
    )


def test_trading_pauses_only_while_the_puck_is_in_play(nhl_fixture):
    closed = market.closed_reason
    assert closed(None) is None  # no game
    assert closed(market.GameNow(False, False, None)) is None  # no feed yet
    pre = dataclasses.replace(pbp(nhl_fixture), state="PRE")
    assert closed(market.GameNow(False, False, pre)) is None  # before puck drop
    assert "in play" in (closed(market.GameNow(False, False, pbp(nhl_fixture))) or "")
    intermission = pbp(nhl_fixture, in_intermission=True)
    assert closed(market.GameNow(False, False, intermission)) is None


def test_after_the_final_trading_waits_for_the_standings(nhl_fixture):
    assert "standings" in (market.closed_reason(market.GameNow(True, False, None)) or "")
    assert market.closed_reason(market.GameNow(True, True, None)) is None  # counted
    just_ended = pbp(nhl_fixture, state="OFF")  # the feed says final before the bot does
    assert market.closed_reason(market.GameNow(False, False, just_ended)) is not None
    assert market.closed_reason(market.GameNow(False, True, just_ended)) is None
