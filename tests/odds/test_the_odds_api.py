from datetime import UTC, datetime, timedelta

import httpx
import pytest

from vezina.odds.cache import Event, Usage
from vezina.odds.providers import FetchError, NHLGame
from vezina.odds.the_odds_api import RATE_LIMIT_BACKOFF, TheOddsAPI, parse_odds, team_abbrev
from vezina.parlays.rules import MONEYLINE, OVER, PUCKLINE, TOTAL, UNDER

START = datetime(2026, 12, 27, 0, tzinfo=UTC)
GAMES = [
    NHLGame(2026020500, "MTL", "STL", START),
    NHLGame(2026020501, "UTA", "TOR", START + timedelta(hours=1)),
]

# Hand-written from The Odds API's documented v4 /odds response
# (the-odds-api.com/liveapi/guides/v4), decimal odds and ISO dates.


def outcome(name: str, price: object, point: float | None = None) -> dict:
    data: dict = {"name": name, "price": price}
    if point is not None:
        data["point"] = point
    return data


def market(key: str, *outcomes: dict) -> dict:
    return {"key": key, "last_update": "2026-12-26T14:58:00Z", "outcomes": list(outcomes)}


def book(key: str, *markets: dict) -> dict:
    return {
        "key": key,
        "title": key.title(),
        "last_update": "2026-12-26T14:59:00Z",
        "markets": list(markets),
    }


H2H = market("h2h", outcome("Montréal Canadiens", 2.3), outcome("St Louis Blues", 1.67))
SPREADS = market(
    "spreads", outcome("Montréal Canadiens", 1.5, 1.5), outcome("St Louis Blues", 2.65, -1.5)
)
TOTALS = market("totals", outcome("Over", 1.91, 6.5), outcome("Under", 1.91, 6.5))


def event(
    event_id: str = "abc123",
    away: str = "Montréal Canadiens",
    home: str = "St Louis Blues",
    start: str = "2026-12-27T00:05:00Z",
    bookmakers: list | None = None,
) -> dict:
    return {
        "id": event_id,
        "sport_key": "icehockey_nhl",
        "commence_time": start,
        "home_team": home,
        "away_team": away,
        "bookmakers": bookmakers
        if bookmakers is not None
        else [book("fanduel", TOTALS), book("draftkings", H2H, SPREADS)],
    }


def test_team_names_map_to_abbrevs():
    assert team_abbrev("Montréal Canadiens") == "MTL"
    assert team_abbrev("Montreal Canadiens") == "MTL"
    assert team_abbrev("St Louis Blues") == "STL"
    assert team_abbrev("St. Louis Blues") == "STL"
    assert team_abbrev("Utah Mammoth") == "UTA"
    assert team_abbrev("Utah Hockey Club") == "UTA"
    assert team_abbrev("Vegas Golden Knights") == "VGK"
    assert team_abbrev("Seattle Sounders") is None
    assert team_abbrev(None) is None


def test_events_match_nhl_games_and_take_the_first_bookmaker_per_market():
    parsed = parse_odds([event()], GAMES, ("draftkings", "fanduel"))
    assert parsed.events == [
        Event("the-odds-api", "abc123", "MTL", "STL", START + timedelta(minutes=5), 2026020500)
    ]
    got = {(p.market, p.outcome, p.point): (p.odds_milli, p.bookmaker) for p in parsed.prices}
    assert got == {
        (MONEYLINE, "MTL", None): (2300, "draftkings"),
        (MONEYLINE, "STL", None): (1670, "draftkings"),
        (PUCKLINE, "MTL", 1.5): (1500, "draftkings"),
        (PUCKLINE, "STL", -1.5): (2650, "draftkings"),
        (TOTAL, OVER, 6.5): (1910, "fanduel"),  # draftkings has no totals
        (TOTAL, UNDER, 6.5): (1910, "fanduel"),
    }
    assert parsed.prices[0].last_update == datetime(2026, 12, 26, 14, 58, tzinfo=UTC)


def test_bookmaker_priority_and_unlisted_books():
    books = [book("betmgm", H2H), book("fanduel", H2H), book("draftkings", H2H)]
    parsed = parse_odds([event(bookmakers=books)], GAMES, ("fanduel", "draftkings"))
    assert {p.bookmaker for p in parsed.prices} == {"fanduel"}
    parsed = parse_odds([event(bookmakers=books)], GAMES, ("caesars",))
    assert parsed.prices == []
    parsed = parse_odds([event(bookmakers=books)], GAMES, ())  # any: the first listed
    assert {p.bookmaker for p in parsed.prices} == {"betmgm"}


def test_a_bad_market_falls_through_to_the_next_bookmaker():
    lopsided = market("h2h", outcome("Montréal Canadiens", 1.2), outcome("St Louis Blues", 1.2))
    books = [book("draftkings", lopsided), book("fanduel", H2H)]
    parsed = parse_odds([event(bookmakers=books)], GAMES, ("draftkings", "fanduel"))
    assert {(p.market, p.bookmaker) for p in parsed.prices} == {(MONEYLINE, "fanduel")}
    garbage = market("h2h", outcome("Montréal Canadiens", "x"), outcome("St Louis Blues", 1.67))
    parsed = parse_odds([event(bookmakers=[book("draftkings", garbage)])], GAMES, ())
    assert parsed.prices == []


def test_teams_swapped_still_match_and_unmatched_events_are_skipped():
    swapped = event("s", away="St Louis Blues", home="Montréal Canadiens")
    far = event("far", start="2026-12-28T12:00:00Z")  # 36 h from the NHL's start
    unknown = event("u", away="Hartford Whalers")
    other = event(
        "o", away="Utah Mammoth", home="Toronto Maple Leafs", start="2026-12-27T01:00:00Z"
    )
    parsed = parse_odds([swapped, far, unknown, other, "junk"], GAMES, ())
    assert [(e.event_id, e.away, e.home, e.nhl_game_id) for e in parsed.events] == [
        ("s", "MTL", "STL", 2026020500),  # the NHL's away/home
        ("o", "UTA", "TOR", 2026020501),
    ]
    assert len(parsed.unmatched) == 2
    with pytest.raises(ValueError):
        parse_odds({"message": "x"}, GAMES, ())


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


HEADERS = {"x-requests-used": "33", "x-requests-remaining": "467", "x-requests-last": "3"}


async def test_fetch_asks_for_three_markets_and_reads_the_usage_headers():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[event()], headers=HEADERS)

    provider = TheOddsAPI(http=client(handler), api_key="secret", bookmakers=("draftkings",))
    fetched = await provider.fetch(GAMES)
    params = dict(seen[0].url.params)
    assert seen[0].url.path == "/v4/sports/icehockey_nhl/odds"
    assert params == {
        "apiKey": "secret",
        "markets": "h2h,spreads,totals",
        "oddsFormat": "decimal",
        "dateFormat": "iso",
        "bookmakers": "draftkings",
    }
    assert fetched.usage == Usage(cost=3, used=33, remaining=467)
    assert "secret" not in fetched.endpoint and "secret" not in repr(provider)
    assert len(fetched.events) == 1 and provider.metered and provider.cost == 3


async def test_without_bookmakers_it_asks_the_us_region():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[])

    fetched = await TheOddsAPI(http=client(handler), api_key="k").fetch(GAMES)
    assert seen[0].url.params["regions"] == "us" and "bookmakers" not in seen[0].url.params
    assert fetched.usage.cost == 3  # no headers: count what it should have cost


def test_no_key_no_calls():
    assert TheOddsAPI().available() == "no ODDS_API_KEY (or [odds] api_key) is set"


@pytest.mark.parametrize("code", [401, 429])
async def test_bad_key_or_quota_spent_halts(code):
    body = {"message": "Usage quota has been reached", "error_code": "OUT_OF_USAGE_CREDITS"}
    headers = {"x-requests-used": "500", "x-requests-remaining": "0"}

    def handler(request):
        return httpx.Response(code, json=body, headers=headers)

    with pytest.raises(FetchError, match=f"HTTP {code}: Usage quota") as caught:
        await TheOddsAPI(http=client(handler), api_key="k").fetch(GAMES)
    assert caught.value.halt and caught.value.usage == Usage(None, 500, 0)
    assert caught.value.retry_after is None


@pytest.mark.parametrize("remaining", ["470", None])
async def test_a_rate_limit_with_credits_left_backs_off_without_halting(remaining):
    headers = {"x-requests-used": "30"}
    if remaining is not None:
        headers["x-requests-remaining"] = remaining

    def handler(request):
        return httpx.Response(429, json={"message": "Too many requests"}, headers=headers)

    with pytest.raises(FetchError, match="HTTP 429: Too many requests") as caught:
        await TheOddsAPI(http=client(handler), api_key="k").fetch(GAMES)
    assert not caught.value.halt
    assert caught.value.retry_after == RATE_LIMIT_BACKOFF == timedelta(minutes=60)


async def test_a_malformed_response_is_a_failed_call_that_keeps_its_usage():
    event = {
        "id": "e1",
        "home_team": "Toronto Maple Leafs",
        "away_team": "Utah Mammoth",
        "commence_time": (START + timedelta(hours=1)).isoformat(),
        "bookmakers": [{"key": "draftkings", "markets": 5}],  # not a list
    }
    body = [event]
    headers = {"x-requests-used": "33", "x-requests-remaining": "467", "x-requests-last": "3"}

    def handler(request):
        return httpx.Response(200, json=body, headers=headers)

    with pytest.raises(FetchError, match="bad response") as caught:
        await TheOddsAPI(http=client(handler), api_key="k").fetch(GAMES)
    assert caught.value.usage == Usage(3, 33, 467) and not caught.value.halt


async def test_server_error_does_not_halt():
    with pytest.raises(FetchError, match="HTTP 500") as caught:
        await TheOddsAPI(http=client(lambda r: httpx.Response(500)), api_key="k").fetch(GAMES)
    assert not caught.value.halt
