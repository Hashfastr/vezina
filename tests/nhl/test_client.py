import httpx
import pytest
import respx

from vezina.nhl.client import BASE_URL, NHLClient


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
async def test_4xx_not_retried(client):
    route = respx.get(f"{BASE_URL}/x").respond(404)
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_json("/x")
    assert route.call_count == 1
