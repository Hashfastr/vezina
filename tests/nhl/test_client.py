import httpx
import pytest
import respx

from vezina.nhl.client import BASE_URL, LANDING_TTL, SHIFT_CHARTS_URL, NHLClient


@pytest.fixture
async def client():
    c = NHLClient(backoff=0)
    yield c
    await c.close()


@respx.mock
async def test_standings(client, nhl_fixture):
    respx.get(f"{BASE_URL}/standings/now").respond(json=nhl_fixture("standings"))
    assert len(await client.standings()) == 32


@respx.mock
async def test_schedule_by_date(client, nhl_fixture):
    from datetime import date

    route = respx.get(f"{BASE_URL}/schedule/2026-11-21").respond(json=nhl_fixture("schedule"))
    assert await client.schedule(date(2026, 11, 21))
    assert route.called


@respx.mock
async def test_landing_and_pbp(client, nhl_fixture):
    respx.get(f"{BASE_URL}/gamecenter/1/landing").respond(json=nhl_fixture("landing_pre"))
    respx.get(f"{BASE_URL}/gamecenter/1/play-by-play").respond(json=nhl_fixture("pbp_final"))
    assert "matchup" in await client.landing(1)
    assert (await client.play_by_play(1)).plays


@respx.mock
async def test_cached_landing_is_reused_and_plain_landing_is_fresh(client, monkeypatch):
    """/tv's landing is shared for LANDING_TTL; settlement and the rest fetch it fresh."""
    route = respx.get(f"{BASE_URL}/gamecenter/1/landing").respond(json={"tvBroadcasts": []})
    now = [1000.0]
    monkeypatch.setattr("vezina.nhl.client.time.monotonic", lambda: now[0])
    assert await client.landing(1, cached=True) == {"tvBroadcasts": []}
    await client.landing(1, cached=True)
    assert route.call_count == 1
    await client.landing(1)
    assert route.call_count == 2  # not cached
    now[0] += LANDING_TTL
    await client.landing(1, cached=True)
    assert route.call_count == 3  # expired


@respx.mock
async def test_retries_5xx_then_succeeds(client):
    route = respx.get(f"{BASE_URL}/x").mock(
        side_effect=[httpx.Response(503), httpx.ConnectError("boom"), httpx.Response(200, json={})]
    )
    assert await client.get_json("/x") == {}
    assert route.call_count == 3


@respx.mock
async def test_gives_up(client):
    respx.get(f"{BASE_URL}/x").respond(503)
    with pytest.raises(httpx.HTTPError):
        await client.get_json("/x")


@respx.mock
async def test_a_timeout_is_named_in_the_log_and_the_error(client, caplog):
    """httpx timeouts have an empty str(): the log line and the final error
    name the exception (G-08)."""
    respx.get(f"{BASE_URL}/x").mock(side_effect=httpx.ReadTimeout(""))
    with pytest.raises(httpx.HTTPError) as raised:
        await client.get_json("/x")
    assert "ReadTimeout('')" in str(raised.value)
    lines = [r.getMessage() for r in caplog.records if r.name == "vezina.nhl.client"]
    assert len(lines) == client.retries + 1
    assert all(line == "NHL API /x failed: ReadTimeout('')" for line in lines)


@respx.mock
async def test_live_polls_can_skip_retries(client):
    """The 5 s live poll fetches play-by-play with retries=0: the next poll is the
    retry, instead of up to ~33 s of retries and backoff on one game."""
    route = respx.get(f"{BASE_URL}/gamecenter/7/play-by-play").respond(503)
    with pytest.raises(httpx.HTTPError):
        await client.play_by_play(7, retries=0)
    assert route.call_count == 1
    with pytest.raises(httpx.HTTPError):
        await client.play_by_play(7)  # other callers keep the client's retries
    assert route.call_count == 1 + client.retries + 1


@respx.mock
async def test_4xx_not_retried(client):
    route = respx.get(f"{BASE_URL}/x").respond(404)
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_json("/x")
    assert route.call_count == 1


@respx.mock
async def test_play_by_play_is_cached_briefly(client, nhl_fixture, monkeypatch):
    from vezina.nhl import client as client_mod

    route = respx.get(f"{BASE_URL}/gamecenter/7/play-by-play").respond(
        json=nhl_fixture("pbp_final")
    )
    clock = [100.0]
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: clock[0])
    await client.play_by_play(7)
    await client.play_by_play(7)  # /period spam within the window: no new request
    assert route.call_count == 1
    clock[0] += client_mod.PBP_CACHE_SECONDS
    await client.play_by_play(7)
    assert route.call_count == 2


@pytest.fixture
def clock(monkeypatch):
    from vezina.nhl import client as client_mod

    now = [100.0]
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])
    return now


@respx.mock
async def test_standings_are_cached_for_a_minute(client, nhl_fixture, clock):
    from vezina.nhl import client as client_mod

    route = respx.get(f"{BASE_URL}/standings/now").respond(json=nhl_fixture("standings"))
    first = await client.standings()
    first.clear()  # callers get their own list: the cache is unharmed
    assert len(await client.standings()) == 32
    assert route.call_count == 1
    clock[0] += client_mod.STANDINGS_TTL
    await client.standings()
    assert route.call_count == 2


@respx.mock
async def test_concurrent_callers_share_one_request(client, nhl_fixture):
    import asyncio

    route = respx.get(f"{BASE_URL}/schedule/now").respond(json=nhl_fixture("schedule"))
    a, b = await asyncio.gather(client.schedule(), client.schedule())
    assert a == b and a is not b
    assert route.call_count == 1


@respx.mock
async def test_failures_are_not_cached(client, nhl_fixture):
    import asyncio

    route = respx.get(f"{BASE_URL}/standings/now").mock(
        side_effect=[httpx.Response(404), httpx.Response(200, json=nhl_fixture("standings"))]
    )
    results = await asyncio.gather(client.standings(), client.standings(), return_exceptions=True)
    assert all(isinstance(r, httpx.HTTPStatusError) for r in results)  # shared failure
    assert len(await client.standings()) == 32
    assert route.call_count == 2


@respx.mock
async def test_a_cancelled_caller_does_not_cancel_the_shared_request(client, nhl_fixture):
    import asyncio

    respx.get(f"{BASE_URL}/standings/now").respond(json=nhl_fixture("standings"))
    first = asyncio.ensure_future(client.standings())
    second = asyncio.ensure_future(client.standings())
    await asyncio.sleep(0)
    first.cancel()
    assert len(await second) == 32


@respx.mock
async def test_club_schedule(client, nhl_fixture, clock):
    from vezina.nhl import client as client_mod

    route = respx.get(f"{BASE_URL}/club-schedule-season/CHI/now").respond(
        json=nhl_fixture("club_schedule_CHI")
    )
    games = await client.club_schedule("CHI")
    assert games and all("CHI" in (g.away, g.home) for g in games)
    clock[0] += client_mod.CLUB_SCHEDULE_TTL - 1
    assert await client.club_schedule("CHI") == games
    assert route.call_count == 1
    clock[0] += 1
    await client.club_schedule("CHI")
    assert route.call_count == 2


@respx.mock
async def test_standings_by_day(client, nhl_fixture, clock):
    from datetime import UTC, datetime, timedelta

    from vezina.nhl import client as client_mod

    today = datetime.now(UTC).date()
    past = today - timedelta(days=30)
    old = respx.get(f"{BASE_URL}/standings/{past.isoformat()}").respond(
        json=nhl_fixture("standings")
    )
    now = respx.get(f"{BASE_URL}/standings/{today.isoformat()}").respond(
        json=nhl_fixture("standings")
    )
    assert len(await client.standings(past)) == 32
    await client.standings(today)
    clock[0] += client_mod.STANDINGS_TTL
    await client.standings(past)  # a past day's standings don't change: still cached
    await client.standings(today)  # today's do
    assert (old.call_count, now.call_count) == (1, 2)
    clock[0] += client_mod.PAST_STANDINGS_TTL
    await client.standings(past)
    assert old.call_count == 2


@respx.mock
async def test_a_body_that_is_not_json_is_retried_then_an_http_error(client):
    route = respx.get(f"{BASE_URL}/x").mock(
        side_effect=[
            httpx.Response(200, text="<html>CDN error</html>"),
            httpx.Response(200, json=[1, 2]),  # JSON, but not an object
            httpx.Response(200, json={"ok": 1}),
        ]
    )
    assert await client.get_json("/x") == {"ok": 1}
    assert route.call_count == 3
    respx.get(f"{BASE_URL}/y").respond(200, text="nope")
    with pytest.raises(httpx.HTTPError):  # what callers catch for "NHL API down"
        await client.get_json("/y")


@respx.mock
async def test_club_schedule_skips_malformed_games(client, nhl_fixture):
    data = nhl_fixture("club_schedule_CHI")
    good = len(data["games"])
    data["games"].append({"id": 5, "awayTeam": {"abbrev": "CHI"}})
    respx.get(f"{BASE_URL}/club-schedule-season/CHI/now").respond(json=data)
    assert len(await client.club_schedule("CHI")) == good


@respx.mock
async def test_shift_charts_gets_the_stats_host_uncached_with_retries(client, nhl_fixture):
    """Shift charts live on api.nhle.com, not BASE_URL; each call is a new request,
    retried like the rest."""
    route = respx.get(SHIFT_CHARTS_URL, params={"cayenneExp": "gameId=2026020359"}).mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(200, json=nhl_fixture("shiftcharts_final")),
            httpx.Response(200, json={"data": [], "total": 0}),
        ]
    )
    assert (await client.shift_charts(2026020359))["total"] == 810
    assert await client.shift_charts(2026020359) == {"data": [], "total": 0}
    assert route.call_count == 3


HEADSHOT = "https://assets.nhle.com/mugs/nhl/20262027/CAR/8480830.png"


@respx.mock
async def test_headshot_is_fetched_once_and_kept(client):
    route = respx.get(HEADSHOT).mock(return_value=httpx.Response(200, content=b"png"))
    assert await client.headshot(HEADSHOT) == b"png"
    assert await client.headshot(HEADSHOT) == b"png"
    assert route.call_count == 1


@respx.mock
async def test_headshot_refuses_other_hosts_and_failures(client):
    other = respx.get("https://example.com/a.png").mock(return_value=httpx.Response(200))
    assert await client.headshot("https://example.com/a.png") is None
    assert await client.headshot("http://assets.nhle.com/a.png") is None
    assert await client.headshot("") is None
    assert other.call_count == 0
    respx.get(HEADSHOT).mock(return_value=httpx.Response(404))
    assert await client.headshot(HEADSHOT) is None
    big = HEADSHOT.replace("8480830", "1")
    respx.get(big).mock(return_value=httpx.Response(200, content=b"x" * 2_000_001))
    assert await client.headshot(big) is None
