from datetime import UTC, datetime, timedelta

import httpx
import pytest

from vezina.odds.cache import Event, Usage
from vezina.odds.providers import THE_ODDS_API, FetchError, NHLGame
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


# ---- player props (vezina-bra) ------------------------------------------------
# Hand-written from the documented /events/{eventId}/odds response: one event,
# outcomes named Over/Under or Yes/No, the player in `description`.

PROPS_EVENT = Event(THE_ODDS_API, "ev-tor-det", "TOR", "DET", START, 2026020595)
MATTHEWS, COMPHER, BOBROVSKY = 8479318, 8477456, 8475683


def player_outcome(name: str, player: str, price: object, point: float | None = None) -> dict:
    return {**outcome(name, price, point), "description": player}


def props_response(*books: dict, event_id: str = "ev-tor-det") -> dict:
    return {
        "id": event_id,
        "sport_key": "icehockey_nhl",
        "commence_time": "2026-12-27T00:10:00Z",
        "home_team": "Detroit Red Wings",
        "away_team": "Toronto Maple Leafs",
        "bookmakers": list(books),
    }


@pytest.fixture
def players(nhl_fixture):
    from vezina.contracts.players import parse_roster

    return parse_roster(nhl_fixture("roster_TOR"), "TOR") + parse_roster(
        nhl_fixture("roster_DET"), "DET"
    )


DK_PROPS = book(
    "draftkings",
    market(
        "player_points",
        player_outcome("Over", "Auston Matthews", 1.95, 1.5),
        player_outcome("Under", "Auston Matthews", 1.87, 1.5),
        player_outcome("Over", "A. Johansson", 3.1, 0.5),  # Albert or Anton: dropped
        player_outcome("Under", "A. Johansson", 1.35, 0.5),
    ),
    market(
        "player_goal_scorer_anytime",
        player_outcome("Yes", "Auston Matthews", 2.2),  # one-sided, as books post it
        player_outcome("Yes", "JT Compher", 4.5),
    ),
    market(
        "player_total_saves",
        player_outcome("Over", "Sergei Bobrovsky", 1.9, 27.5),
        player_outcome("Under", "Sergei Bobrovsky", 1.9, 27.5),
        player_outcome("Over", "Auston Matthews", 1.9, 0.5),  # a skater's saves: dropped
    ),
)
FD_PROPS = book(
    "fanduel",
    market(
        "player_points",
        player_outcome("Over", "Auston Matthews", 1.5, 1.5),  # DK's 1.5 line wins
        player_outcome("Under", "Auston Matthews", 2.5, 1.5),
        player_outcome("Over", "Auston Matthews", 1.25, 0.5),  # a line DK hasn't: kept
        player_outcome("Under", "Auston Matthews", 3.9, 0.5),
        player_outcome("Over", "Jake McCabe", 1.3, 0.5),  # margin 1.4: implausible
        player_outcome("Under", "Jake McCabe", 1.3, 0.5),
        player_outcome("Over", "Morgan Rielly", 2.0, 1.25),  # not a half point
        player_outcome("Over", "John Tavares", 2.1, 0.5),  # Over priced twice
        player_outcome("Over", "John Tavares", 2.2, 0.5),
    ),
    market(
        "player_goal_scorer_anytime",
        player_outcome("Yes", "Auston Matthews", 2.4),  # DK has him: ignored
        player_outcome("No", "Auston Matthews", 1.6),
        player_outcome("Yes", "Dakota Joshua", 151.0),  # past MAX_PROP_ODDS
    ),
    market(
        "player_points_alternate",
        player_outcome("Over", "Auston Matthews", 9.9, 1.5),  # main lines first
        player_outcome("Over", "Auston Matthews", 4.0, 2.5),  # a new line: kept
    ),
)
ALL_PROPS = (
    "player_points",
    "player_goal_scorer_anytime",
    "player_total_saves",
    "player_points_alternate",
)


def lines_of(parsed) -> set[tuple]:
    return {(p.market, p.player_id, p.outcome, p.point, p.odds_milli, p.bookmaker) for p in parsed}


def test_props_are_read_per_player_line_by_bookmaker_priority(players):
    from vezina.odds.the_odds_api import parse_props

    data = props_response(FD_PROPS, DK_PROPS)
    parsed = parse_props(data, PROPS_EVENT, ALL_PROPS, ("draftkings", "fanduel"), players)
    assert lines_of(parsed.props) == {
        ("points", MATTHEWS, OVER, 1.5, 1950, "draftkings"),
        ("points", MATTHEWS, UNDER, 1.5, 1870, "draftkings"),
        ("points", MATTHEWS, OVER, 0.5, 1250, "fanduel"),
        ("points", MATTHEWS, UNDER, 0.5, 3900, "fanduel"),
        ("points", MATTHEWS, OVER, 2.5, 4000, "fanduel"),
        ("anytime_goal", MATTHEWS, "yes", None, 2200, "draftkings"),
        ("anytime_goal", COMPHER, "yes", None, 4500, "draftkings"),
        ("saves", BOBROVSKY, OVER, 27.5, 1900, "draftkings"),
        ("saves", BOBROVSKY, UNDER, 27.5, 1900, "draftkings"),
    }
    assert {p.player for p in parsed.props} == {
        "Auston Matthews",
        "J.T. Compher",  # the NHL's name, not the bookmaker's
        "Sergei Bobrovsky",
    }
    assert parsed.unmatched == ["A. Johansson", "Auston Matthews"]  # ... and a skater's saves
    assert all(p.event_id == "ev-tor-det" for p in parsed.props)


def test_a_prop_line_with_a_side_unusably_priced_is_dropped(players):
    """Its other side alone would be offered with no margin check."""
    from vezina.odds.the_odds_api import parse_props

    dk = book(
        "draftkings",
        market(
            "player_points",
            player_outcome("Over", "Auston Matthews", 9.0, 1.5),
            player_outcome("Under", "Auston Matthews", 1.0, 1.5),  # not over 1.00
            player_outcome("Over", "Auston Matthews", 3.0, 2.5),
            player_outcome("Under", "Auston Matthews", 151.0, 2.5),  # past MAX_PROP_ODDS
            player_outcome("Over", "Auston Matthews", 1.25, 0.5),
            player_outcome("Under", "Auston Matthews", 3.9, 0.5),
        ),
    )
    parsed = parse_props(props_response(dk), PROPS_EVENT, ("player_points",), (), players)
    assert lines_of(parsed.props) == {
        ("points", MATTHEWS, OVER, 0.5, 1250, "draftkings"),
        ("points", MATTHEWS, UNDER, 0.5, 3900, "draftkings"),
    }


def test_two_of_a_bookmakers_names_on_one_player_drop_his_lines_there(players):
    """A namesake not on the cached rosters (or a name written two ways): which
    lines are the rostered player's is unknown; the next bookmaker's are used."""
    from vezina.odds.the_odds_api import parse_props

    dk = book(
        "draftkings",
        market(
            "player_points",
            player_outcome("Over", "Auston Matthews", 1.95, 1.5),
            player_outcome("Under", "Auston Matthews", 1.87, 1.5),
            player_outcome("Over", "A. Matthews", 1.5, 2.5),  # resolves to him too
        ),
    )
    fd = book(
        "fanduel",
        market(
            "player_points",
            player_outcome("Over", "Auston Matthews", 2.0, 1.5),
            player_outcome("Under", "Auston Matthews", 1.8, 1.5),
        ),
    )
    data = props_response(dk, fd)
    parsed = parse_props(data, PROPS_EVENT, ("player_points",), ("draftkings", "fanduel"), players)
    assert lines_of(parsed.props) == {
        ("points", MATTHEWS, OVER, 1.5, 2000, "fanduel"),
        ("points", MATTHEWS, UNDER, 1.5, 1800, "fanduel"),
    }
    assert parsed.unmatched == ["Auston Matthews", "A. Matthews"]


def test_props_of_another_event_are_refused(players):
    from vezina.odds.the_odds_api import parse_props

    with pytest.raises(ValueError, match="not ev-tor-det"):
        parse_props(props_response(DK_PROPS, event_id="other"), PROPS_EVENT, ALL_PROPS, (), [])
    with pytest.raises(ValueError):
        parse_props([], PROPS_EVENT, ALL_PROPS, (), players)


def test_every_configurable_prop_market_is_read():
    from vezina.config import PROP_MARKET_KEYS
    from vezina.odds.the_odds_api import PROP_API_MARKETS
    from vezina.parlays.rules import PROP_MARKETS

    assert set(PROP_API_MARKETS) == set(PROP_MARKET_KEYS)
    assert set(PROP_API_MARKETS.values()) == set(PROP_MARKETS)


async def test_props_call_one_event_and_count_its_markets(players):
    from vezina.odds.cache import PROPS

    seen = []
    headers = {"x-requests-used": "45", "x-requests-remaining": "455", "x-requests-last": "3"}

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json=props_response(DK_PROPS), headers=headers)

    api = TheOddsAPI(http=client(handler), api_key="k", bookmakers=("draftkings",))
    fetched = await api.props(PROPS_EVENT, ALL_PROPS, players)
    [url] = seen
    assert url.path == "/v4/sports/icehockey_nhl/events/ev-tor-det/odds"
    assert url.params["markets"] == ",".join(ALL_PROPS)
    assert url.params["bookmakers"] == "draftkings" and url.params["apiKey"] == "k"
    assert fetched.kind == PROPS and fetched.event_id == "ev-tor-det"
    assert fetched.usage == Usage(3, 45, 455)  # the markets that had data, as billed
    assert fetched.markets == ("points", "anytime_goal", "saves")  # alternates merge in
    assert "apiKey" not in fetched.endpoint and "ev-tor-det" in fetched.endpoint
    assert len(fetched.props) == 6
    assert api.props_cost(ALL_PROPS) == 4
    # a new start time from the API is kept for the event
    assert fetched.events[0].commence_time == datetime(2026, 12, 27, 0, 10, tzinfo=UTC)


async def test_props_without_usage_headers_count_their_worst_cost(players):
    def handler(request):
        return httpx.Response(200, json=props_response())  # no bookmakers yet

    api = TheOddsAPI(http=client(handler), api_key="k")
    fetched = await api.props(PROPS_EVENT, ALL_PROPS, players)
    assert fetched.props == () and fetched.usage.cost == 4


async def test_a_props_call_refused_for_the_key_halts():
    def handler(request):
        return httpx.Response(401, json={"message": "API key is not valid"})

    with pytest.raises(FetchError, match="HTTP 401") as caught:
        await TheOddsAPI(http=client(handler), api_key="bad").props(PROPS_EVENT, ALL_PROPS, [])
    assert caught.value.halt


async def test_the_event_list_is_free_and_matched_to_nhl_games():
    from vezina.odds.cache import EVENTS

    def handler(request):
        assert request.url.path == "/v4/sports/icehockey_nhl/events"
        listed = [{k: v for k, v in event().items() if k != "bookmakers"}]
        return httpx.Response(200, json=listed, headers={"x-requests-last": "0"})

    fetched = await TheOddsAPI(http=client(handler), api_key="k").events(GAMES)
    assert fetched.kind == EVENTS and fetched.usage.cost == 0 and fetched.prices == ()
    assert [(e.event_id, e.nhl_game_id) for e in fetched.events] == [("abc123", 2026020500)]
