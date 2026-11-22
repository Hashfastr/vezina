import asyncio

import httpcore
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


class FakeStream(httpcore.AsyncNetworkStream):
    """A socket that records what was sent and answers with a canned response."""

    def __init__(self, log, reply=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", delay=0.0):
        self.log, self.reply, self.delay = log, reply, delay

    async def read(self, max_bytes, timeout=None):
        await asyncio.sleep(self.delay)
        data, self.reply = self.reply[:max_bytes], self.reply[max_bytes:]
        return data

    async def write(self, buffer, timeout=None):
        self.log.setdefault("sent", b"")
        self.log["sent"] += buffer

    async def aclose(self):
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.log["sni"] = server_hostname
        return self

    def get_extra_info(self, info):
        return None


@pytest.fixture
def sockets(monkeypatch):
    """Replace real sockets: records each connect target, never touches the network."""
    log: dict = {"connects": [], "delay": 0.0}

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            log["connects"].append((host, port))
            return FakeStream(log, delay=log["delay"])

    monkeypatch.setattr(safe_http, "_inner_backend", Backend)
    return log


async def test_connects_to_the_checked_address_with_host_and_sni_kept(dns, sockets):
    async with httpx.AsyncClient() as http:
        assert (await safe_get(http, "https://feeds.example/rss")).content == b"ok"
    assert sockets["connects"] == [("93.184.215.14", 443)]
    assert sockets["sni"] == "feeds.example"
    assert b"Host: feeds.example\r\n" in sockets["sent"]


async def test_dns_answer_changing_after_the_check_is_not_followed(dns, sockets, monkeypatch):
    answers = iter([["93.184.215.14"], ["127.0.0.1"]])

    async def rebinding(host, port):
        return next(answers)

    monkeypatch.setattr(safe_http, "resolve_host", rebinding)
    async with httpx.AsyncClient() as http:
        await safe_get(http, "http://feeds.example:8080/rss")
    assert sockets["connects"] == [("93.184.215.14", 8080)]


async def test_unchecked_host_is_never_connected(sockets):
    backend = safe_http._PinnedBackend()
    with pytest.raises(UnsafeURL):
        await backend.connect_tcp("feeds.example", 443)
    assert sockets["connects"] == []


async def test_whole_exchange_has_a_deadline(dns, sockets, monkeypatch):
    monkeypatch.setattr(safe_http, "DEADLINE_SECONDS", 0.05)
    sockets["delay"] = 1.0
    async with httpx.AsyncClient() as http:
        with pytest.raises(TimeoutError):
            await safe_get(http, "https://feeds.example/slow")


@pytest.mark.parametrize(
    "address",
    [
        "::127.0.0.1",  # IPv4-compatible
        "::10.0.0.1",
        "64:ff9b::7f00:1",  # NAT64 -> 127.0.0.1
        "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254
        "::ffff:127.0.0.1",  # IPv4-mapped
        "2002:7f00:1::",  # 6to4 of 127.0.0.1
        "2002:c0a8:101::1",  # 6to4 of 192.168.1.1
    ],
)
def test_ipv6_with_embedded_private_ipv4_refused(address):
    assert not safe_http.is_public(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "2606:4700::1111", "64:ff9b::5db8:d70e"])
def test_public_addresses_allowed(address):
    assert safe_http.is_public(address)


async def test_embedded_private_ipv4_refused_end_to_end(monkeypatch):
    async def resolve(host, port):
        return ["64:ff9b::7f00:1"]

    monkeypatch.setattr(safe_http, "resolve_host", resolve)
    with pytest.raises(UnsafeURL):
        await check_public("https://feeds.example/")
