import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx

from vezina.contracts.client import CapWagesClient
from vezina.contracts.players import Player

FIXTURES = Path(__file__).parent.parent / "fixtures" / "capwages"
API = "https://capwages.com/api/players/"
MISSING = httpx.Response(404, json={"error": "Player not found"})


def record(name, **player):
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    data["data"]["player"].update(player)
    return httpx.Response(200, json=data)


@pytest.fixture
async def client():
    c = CapWagesClient()
    yield c
    await c.close()


@respx.mock
async def test_finds_by_name(client):
    route = respx.get(API + "quinn-hughes").mock(return_value=record("quinn-hughes"))
    found = await client.find(Player(8480800, "Quinn", "Hughes", "MIN", "D"))
    assert found is not None and found.slug == "quinn-hughes"
    assert route.calls[0].request.headers["User-Agent"].startswith("Vezina")


@respx.mock
async def test_namesake_is_found_by_nhl_id(client):
    respx.get(API + "sebastian-aho").mock(
        return_value=record("quinn-hughes", nhlId=1, slug="sebastian-aho")
    )
    second = respx.get(API + "sebastian-aho-1").mock(
        return_value=record("quinn-hughes", nhlId=2, slug="sebastian-aho-1")
    )
    player = Player(2, "Sebastian", "Aho", "CAR", "C")
    found = await client.find(player)
    assert found is not None and found.slug == "sebastian-aho-1"
    # remembered: the next lookup goes straight to the right slug (cached here)
    assert (await client.find(player)).slug == "sebastian-aho-1"
    assert second.call_count == 1


@respx.mock
async def test_other_spellings_are_tried(client):
    respx.get(API + "zachary-bolduc").mock(return_value=MISSING)
    respx.get(API + "zac-bolduc").mock(return_value=MISSING)
    respx.get(API + "zach-bolduc").mock(return_value=MISSING)
    respx.get(API + "zack-bolduc").mock(
        return_value=record("quinn-hughes", nhlId=9, slug="zack-bolduc")
    )
    found = await client.find(Player(9, "Zachary", "Bolduc", "MTL", "C"))
    assert found is not None and found.slug == "zack-bolduc"


@respx.mock
async def test_suffixes_stop_at_the_first_gap(client):
    respx.get(API + "a-b").mock(return_value=record("quinn-hughes", nhlId=1, slug="a-b"))
    respx.get(API + "a-b-1").mock(return_value=MISSING)
    later = respx.get(API + "a-b-2").mock(return_value=MISSING)
    assert await client.find(Player(2, "A", "B", "TOR", "C")) is None
    assert not later.called


@respx.mock
async def test_unreachable_raises(client):
    respx.get(API + "a-b").mock(return_value=httpx.Response(503))
    with pytest.raises(httpx.HTTPError):
        await client.player("a-b")
    respx.get(API + "c-d").mock(return_value=httpx.Response(200, text="<html>challenge</html>"))
    with pytest.raises(httpx.HTTPError):
        await client.player("c-d")


@respx.mock
async def test_responses_are_cached(client):
    route = respx.get(API + "quinn-hughes").mock(return_value=record("quinn-hughes"))
    missing = respx.get(API + "nobody").mock(return_value=MISSING)
    await client.player("quinn-hughes")
    await client.player("quinn-hughes")
    assert await client.player("nobody") is None
    assert await client.player("nobody") is None
    assert route.call_count == 1 and missing.call_count == 1


@respx.mock
async def test_guess_uses_the_text_as_a_slug(client):
    respx.get(API + "gavin-mckenna").mock(return_value=record("quinn-hughes", slug="gavin-mckenna"))
    assert (await client.guess("Gavin McKenna")).slug == "gavin-mckenna"
    assert await client.guess("!!!") is None


async def test_requests_in_flight_are_capped():
    from vezina.contracts import client as client_mod

    in_flight = peak = 0

    async def slow(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return MISSING

    http = httpx.AsyncClient(base_url="https://capwages.com", transport=httpx.MockTransport(slow))
    c = CapWagesClient(http)
    await asyncio.gather(*(c.player(f"player-{n}") for n in range(6)))
    await c.close()
    assert peak == client_mod.CONCURRENT_REQUESTS
