from datetime import UTC, datetime

import httpx
import pytest

from vezina.odds import nhl_feed
from vezina.odds.cache import Event
from vezina.odds.nhl_feed import NHLPartnerFeed, american, parse_feed
from vezina.odds.providers import FetchError
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER

START = datetime(2026, 12, 27, 0, tzinfo=UTC)

# Hand-written from the feed's schema (see vezina.odds.nhl_feed's docstring:
# the community client github.com/renenunezg/momentumnhl); no game day had
# been recorded yet when this was written.


def team(abbrev: str, *odds: tuple[str, object, str]) -> dict:
    return {
        "abbrev": abbrev,
        "odds": [{"description": d, "value": v, "qualifier": q} for d, v, q in odds],
    }


def game(game_id: int = 2026020500, away=None, home=None, start: str = "2026-12-27T00:00:00Z"):
    return {
        "gameId": game_id,
        "gameType": 2,
        "startTimeUTC": start,
        "awayTeam": away
        or team(
            "BOS",
            ("MONEY_LINE_2_WAY", "+130", ""),
            ("PUCK_LINE", "-200", "+1.5"),
            ("OVER_UNDER", "-110", "O6.5"),
            ("MONEY_LINE_3_WAY", "+250", ""),  # regulation only: not offered
        ),
        "homeTeam": home
        or team(
            "TOR",
            ("MONEY_LINE_2_WAY", -150, ""),
            ("PUCK_LINE", "+165", "-1.5"),
            ("OVER_UNDER", "-110", "U6.5"),
            ("OVER_UNDER", "-110", "O6.5"),  # repeated under the other team
            ("MONEY_LINE_3_WAY", "+300", "Draw"),
        ),
    }


def feed(*games: dict) -> dict:
    data: dict = {
        "currentOddsDate": "2026-12-26",
        "bettingPartner": {"partnerId": 9, "name": "DraftKings", "country": "USA"},
        "games": list(games),
    }
    if games:
        data["lastUpdatedUTC"] = "2026-12-26T15:00:00Z"
    return data


def test_american_values():
    assert [american(v) for v in (-150, "-150", "+130", "EVEN", "even", 130.0, "100")] == [
        -150,
        -150,
        130,
        100,
        100,
        130,
        100,
    ]
    assert [american(v) for v in (None, "", "N/A", 99, -99, 1.5, True, [], "-150.5")] == [None] * 9
    # non-finite values are one bad entry (inf would overflow int(), NaN fail it)
    assert [american(v) for v in ("inf", "-Infinity", "NaN", float("inf"), float("nan"))] == [
        None
    ] * 5


def test_a_game_parses_into_matched_events_and_validated_prices():
    events, prices = parse_feed(feed(game()))
    assert events == [Event("nhl", "2026020500", "BOS", "TOR", START, 2026020500)]
    got = {(p.market, p.outcome, p.point): p.odds_milli for p in prices}
    assert got == {
        (MONEYLINE, "BOS", None): 2300,
        (MONEYLINE, "TOR", None): 1666,
        (PUCKLINE, "BOS", 1.5): 1500,
        (PUCKLINE, "TOR", -1.5): 2650,
        (TOTAL, OVER, 6.5): 1909,
        (TOTAL, UNDER, 6.5): 1909,
    }
    assert {p.bookmaker for p in prices} == {"draftkings"}
    assert {p.last_update for p in prices} == {datetime(2026, 12, 26, 15, tzinfo=UTC)}


def test_an_empty_slate():
    assert parse_feed(feed()) == ([], [])
    assert parse_feed({"currentOddsDate": "2026-12-25"}) == ([], [])


@pytest.mark.parametrize(
    ("away", "home", "markets"),
    [
        # one side's moneyline missing: no moneyline
        (
            team("BOS", ("PUCK_LINE", "-200", "+1.5")),
            team("TOR", ("MONEY_LINE_2_WAY", -150, ""), ("PUCK_LINE", "+165", "-1.5")),
            {PUCKLINE},
        ),
        # puck-line points not opposite
        (
            team("BOS", ("MONEY_LINE_2_WAY", "+130", ""), ("PUCK_LINE", "-200", "+1.5")),
            team("TOR", ("MONEY_LINE_2_WAY", -150, ""), ("PUCK_LINE", "+165", "-2.5")),
            {MONEYLINE},
        ),
        # totals on different points
        (
            team("BOS", ("OVER_UNDER", "-110", "O6.5")),
            team("TOR", ("OVER_UNDER", "-110", "U5.5")),
            set(),
        ),
        # a moneyline far from a bookmaker's margin (both sides the favourite)
        (
            team("BOS", ("MONEY_LINE_2_WAY", -300, "")),
            team("TOR", ("MONEY_LINE_2_WAY", -300, "")),
            set(),
        ),
        # garbage values and qualifiers are skipped, the rest kept
        (
            team(
                "BOS",
                ("MONEY_LINE_2_WAY", "+130", ""),
                ("PUCK_LINE", "OFF", "+1.5"),
                ("OVER_UNDER", "-110", "X6.5"),
            ),
            team("TOR", ("MONEY_LINE_2_WAY", -150, ""), ("PUCK_LINE", "+165", "abc")),
            {MONEYLINE},
        ),
    ],
)
def test_a_bad_market_is_dropped_not_the_game(away, home, markets):
    events, prices = parse_feed(feed(game(away=away, home=home)))
    assert len(events) == 1
    assert {p.market for p in prices} == markets


def test_malformed_games_are_skipped():
    broken = [
        {"gameId": "x", "startTimeUTC": "2026-12-27T00:00:00Z"},
        {**game(2), "startTimeUTC": "tonight"},
        {**game(3), "awayTeam": None},
        "not a game",
        {**game(4), "homeTeam": {"odds": []}},  # no abbrev
    ]
    events, _ = parse_feed(feed(*broken, game(5)))
    assert [e.event_id for e in events] == ["5"]
    with pytest.raises(ValueError):
        parse_feed([])
    with pytest.raises(ValueError):
        parse_feed({"games": {}})


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fetch_asks_the_country_feed_like_a_browser():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=feed(game()))

    provider = NHLPartnerFeed(http=client(handler), country="CA")
    fetched = await provider.fetch([])
    assert str(seen[0].url) == "https://api-web.nhle.com/v1/partner-game/CA/now"
    assert seen[0].headers["User-Agent"] == nhl_feed.USER_AGENT
    assert fetched.endpoint == "/v1/partner-game/CA/now"
    assert (fetched.usage.cost, len(fetched.events), len(fetched.prices)) == (0, 1, 6)
    assert provider.available() is None and not provider.metered


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (httpx.Response(503), "HTTP 503"),
        (httpx.Response(200, text="<html>"), "bad response"),
        (httpx.Response(200, json=[1, 2]), "bad response"),
    ],
)
async def test_fetch_failures_raise_fetch_error(response, status):
    provider = NHLPartnerFeed(http=client(lambda request: response))
    with pytest.raises(FetchError, match=status) as caught:
        await provider.fetch([])
    assert not caught.value.halt


async def test_fetch_unreachable():
    def handler(request):
        raise httpx.ConnectError("down")

    with pytest.raises(FetchError, match="unreachable"):
        await NHLPartnerFeed(http=client(handler)).fetch([])
