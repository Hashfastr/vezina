import asyncio

import httpx
import pytest
import respx

from vezina.feeds import safe_http
from vezina.feeds.safe_http import TooLarge, UnsafeURL, check_public, safe_get


@pytest.fixture
def dns(monkeypatch):
    table = {"feeds.example": ["93.184.215.14"], "internal.example": ["10.0.0.5"]}

    async def resolve(host, port):
        if host in table:
            return table[host]
        try:
            import ipaddress

            return [str(ipaddress.ip_address(host))]
        except ValueError:
            raise OSError("no such host") from None

    monkeypatch.setattr(safe_http, "resolve_host", resolve)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://internal.example/feed",
        "http://192.168.1.1/",
        "file:///etc/passwd",
        "http://nowhere.example/",
    ],
)
async def test_non_public_targets_refused(dns, url):
    with pytest.raises(UnsafeURL):
        await check_public(url)


@respx.mock
async def test_redirect_into_private_network_refused(dns):
    respx.get("https://feeds.example/rss").mock(
        return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/x"})
    )
    meta = respx.get("http://169.254.169.254/x").mock(return_value=httpx.Response(200))
    async with httpx.AsyncClient() as http:
        with pytest.raises(UnsafeURL):
            await safe_get(http, "https://feeds.example/rss")
    assert not meta.called


@respx.mock
async def test_public_redirect_followed(dns):
    respx.get("https://feeds.example/old").mock(
        return_value=httpx.Response(301, headers={"Location": "/new"})
    )
    respx.get("https://feeds.example/new").mock(return_value=httpx.Response(200, content=b"ok"))
    async with httpx.AsyncClient() as http:
        assert (await safe_get(http, "https://feeds.example/old")).content == b"ok"


@respx.mock
async def test_oversized_body_refused(dns, monkeypatch):
    monkeypatch.setattr(safe_http, "MAX_BYTES", 10)
    respx.get("https://feeds.example/big").mock(return_value=httpx.Response(200, content=b"x" * 11))
    async with httpx.AsyncClient() as http:
        with pytest.raises(TooLarge):
            await safe_get(http, "https://feeds.example/big")


async def test_whole_exchange_has_a_deadline(dns, monkeypatch):
    monkeypatch.setattr(safe_http, "DEADLINE_SECONDS", 0.05)

    async def drip(request):
        await asyncio.sleep(1)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(drip)) as http:
        with pytest.raises(TimeoutError):
            await safe_get(http, "https://feeds.example/slow")
