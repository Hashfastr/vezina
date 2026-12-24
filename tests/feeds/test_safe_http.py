import asyncio
import contextlib
import gzip
import random
import tracemalloc
import zlib
from collections.abc import Iterator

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
async def test_redirect_loop_gives_up(dns):
    loop = respx.get("https://feeds.example/loop").mock(
        return_value=httpx.Response(302, headers={"Location": "/loop"})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(UnsafeURL, match="too many redirects"):
            await safe_get(http, "https://feeds.example/loop")
    assert loop.call_count == safe_http.MAX_REDIRECTS + 1


@respx.mock
async def test_redirect_to_another_scheme_refused(dns):
    respx.get("https://feeds.example/rss").mock(
        return_value=httpx.Response(302, headers={"Location": "file:///etc/passwd"})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(UnsafeURL):
            await safe_get(http, "https://feeds.example/rss")


@respx.mock
async def test_error_status_raises_but_not_modified_is_returned(dns):
    respx.get("https://feeds.example/gone").mock(return_value=httpx.Response(404))
    respx.get("https://feeds.example/same").mock(return_value=httpx.Response(304))
    async with httpx.AsyncClient() as http:
        with pytest.raises(httpx.HTTPStatusError):
            await safe_get(http, "https://feeds.example/gone")
        assert (await safe_get(http, "https://feeds.example/same")).status_code == 304


@respx.mock
async def test_oversized_body_refused(dns, monkeypatch):
    monkeypatch.setattr(safe_http, "MAX_BYTES", 10)
    respx.get("https://feeds.example/big").mock(return_value=httpx.Response(200, content=b"x" * 11))
    async with httpx.AsyncClient() as http:
        with pytest.raises(TooLarge):
            await safe_get(http, "https://feeds.example/big")


OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


class FakeStream(httpcore.AsyncNetworkStream):
    """A socket that records what was sent and answers with a canned response."""

    def __init__(self, log, reply=OK, delay=0.0):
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
    """Replace real sockets: records each connect target, never touches the network.
    Each connection answers with the raw bytes in `log["reply"]`."""
    log: dict = {"connects": [], "delay": 0.0, "reply": OK}

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            log["connects"].append((host, port))
            return FakeStream(log, reply=log["reply"], delay=log["delay"])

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


async def test_falls_back_to_the_next_checked_address(dns, monkeypatch):
    """An unreachable first address (no IPv6 route) doesn't fail the fetch."""
    connects: list = []
    log: dict = {}

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            connects.append(host)
            if ":" in host:
                raise httpcore.ConnectError("Network is unreachable")
            return FakeStream(log)

    async def resolve(host, port):
        return ["2606:4700::1111", "2606:4700::1111", "93.184.215.14"]

    monkeypatch.setattr(safe_http, "_inner_backend", Backend)
    monkeypatch.setattr(safe_http, "resolve_host", resolve)
    async with httpx.AsyncClient() as http:
        assert (await safe_get(http, "https://feeds.example/rss")).content == b"ok"
    assert connects == ["2606:4700::1111", "93.184.215.14"]  # duplicate tried once
    assert log["sni"] == "feeds.example"


async def test_every_checked_address_unreachable_raises_connect_error(dns, monkeypatch):
    connects: list = []

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            connects.append(host)
            raise httpcore.ConnectTimeout("timed out")

    async def resolve(host, port):
        return ["2606:4700::1111", "93.184.215.14"]

    monkeypatch.setattr(safe_http, "_inner_backend", Backend)
    monkeypatch.setattr(safe_http, "resolve_host", resolve)
    async with httpx.AsyncClient() as http:
        with pytest.raises(httpx.ConnectTimeout):
            await safe_get(http, "https://feeds.example/rss")
    assert connects == ["2606:4700::1111", "93.184.215.14"]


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
        "::ffff:0:7f00:1",  # IPv4-translated (SIIT) -> 127.0.0.1
        "::ffff:0:a00:1",  # IPv4-translated -> 10.0.0.1
    ],
)
def test_ipv6_with_embedded_private_ipv4_refused(address):
    assert not safe_http.is_public(address)


@pytest.mark.parametrize(
    "address",
    ["fec0::1", "fe80::1%eth0", "224.0.0.1", "239.255.255.250", "ff0e::1", "::ffff:0:e000:1"],
)
def test_site_local_link_local_and_multicast_refused(address):
    # fec0::/10 and global-scope multicast pass `ipaddress.is_global`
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


@pytest.fixture
def keepalive_sockets(monkeypatch):
    """Like `sockets`, but each connection can answer several requests."""
    log: dict = {"connects": []}

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            log["connects"].append((host, port))
            return FakeStream(log, reply=OK * 3)

    monkeypatch.setattr(safe_http, "_inner_backend", Backend)
    return log


async def test_reuse_connections_shares_one_connection(dns, keepalive_sockets):
    async with httpx.AsyncClient() as http, safe_http.reuse_connections():
        for _ in range(3):
            assert (await safe_get(http, "https://feeds.example/rss")).content == b"ok"
    assert keepalive_sockets["connects"] == [("93.184.215.14", 443)]
    assert keepalive_sockets["sent"].count(b"Host: feeds.example\r\n") == 3


async def test_without_reuse_each_call_connects(dns, keepalive_sockets):
    async with httpx.AsyncClient() as http:
        for _ in range(2):
            await safe_get(http, "https://feeds.example/rss")
    assert len(keepalive_sockets["connects"]) == 2


async def test_reused_pool_still_checks_every_request(dns, keepalive_sockets):
    async with httpx.AsyncClient() as http, safe_http.reuse_connections():
        await safe_get(http, "https://feeds.example/rss")
        with pytest.raises(UnsafeURL):
            await safe_get(http, "http://internal.example/feed")
        with pytest.raises(UnsafeURL):
            await safe_get(http, "http://127.0.0.1/")
    assert keepalive_sockets["connects"] == [("93.184.215.14", 443)]


async def test_reused_pool_refuses_a_redirect_into_the_lan(dns, keepalive_sockets):
    redirect = b"HTTP/1.1 302 Found\r\nLocation: http://10.0.0.5/x\r\nContent-Length: 0\r\n\r\n"

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            keepalive_sockets["connects"].append((host, port))
            return FakeStream(keepalive_sockets, reply=OK + redirect)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(safe_http, "_inner_backend", Backend)
        async with httpx.AsyncClient() as http, safe_http.reuse_connections():
            await safe_get(http, "https://feeds.example/rss")
            with pytest.raises(UnsafeURL):
                await safe_get(http, "https://feeds.example/moved")
    assert keepalive_sockets["connects"] == [("93.184.215.14", 443)]


async def test_reuse_connections_nests_and_closes():
    async with safe_http.reuse_connections():
        outer = safe_http._shared.get()
        async with safe_http.reuse_connections():
            assert safe_http._shared.get() is outer
        assert safe_http._shared.get() is outer
    assert safe_http._shared.get() is None
    assert outer is not None and outer.client.is_closed


async def test_out_of_range_port_is_unsafe_not_a_crash(dns):
    with pytest.raises(UnsafeURL, match="port"):
        await check_public("http://feeds.example:99999/feed")


async def test_idna_invalid_host_is_unsafe_not_a_crash(monkeypatch):
    async def resolve(host, port):
        raise UnicodeError("label empty or too long")

    monkeypatch.setattr(safe_http, "resolve_host", resolve)
    with pytest.raises(UnsafeURL, match="resolve"):
        await check_public("http://a..b/feed")


# Content-Encoding: these replies go through `sockets`, so the body reaches
# safe_get exactly as sent on the wire (still encoded).

PAGE = b"<rss>" + b"hockey " * 200 + b"</rss>"


def reply(body: bytes, *headers: str, status: str = "200 OK") -> bytes:
    """A raw HTTP/1.1 response carrying `body` byte for byte."""
    head = "".join(f"{header}\r\n" for header in headers)
    return f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n{head}\r\n".encode() + body


def raw_deflate(data: bytes) -> bytes:
    deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return deflate.compress(data) + deflate.flush()


@pytest.fixture(scope="module")
def gzip_bomb() -> bytes:
    """64 MiB of zeros, gzipped (about 64 KB), built 1 MiB at a time."""
    gz = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    block = bytes(1 << 20)
    return b"".join(gz.compress(block) for _ in range(64)) + gz.flush()


@contextlib.contextmanager
def heap_growth() -> Iterator[list[int]]:
    """Appends, on exit, the peak growth of the Python heap inside the block."""
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    peak: list[int] = []
    try:
        yield peak
    finally:
        peak.append(tracemalloc.get_traced_memory()[1] - base)
        if started:
            tracemalloc.stop()


async def test_body_is_requested_unencoded(dns, sockets):
    async with httpx.AsyncClient() as http:
        await safe_get(http, "https://feeds.example/rss", {"Accept-Encoding": "br"})
    assert b"Accept-Encoding: identity\r\n" in sockets["sent"]
    assert sockets["sent"].lower().count(b"accept-encoding") == 1


@pytest.mark.parametrize(
    ("encoding", "body"),
    [
        ("gzip", gzip.compress(PAGE)),
        ("x-gzip", gzip.compress(PAGE)),
        ("GZip, identity", gzip.compress(PAGE)),
        ("deflate", zlib.compress(PAGE)),  # zlib-wrapped, as the RFC says
        ("deflate", raw_deflate(PAGE)),  # raw: a common server quirk
        ("identity", PAGE),
    ],
)
async def test_one_compression_layer_is_decoded(dns, sockets, encoding, body):
    sockets["reply"] = reply(body, f"Content-Encoding: {encoding}")
    async with httpx.AsyncClient() as http:
        assert (await safe_get(http, "https://feeds.example/rss")).content == PAGE


async def test_gzip_over_several_network_reads_is_decoded(dns, sockets):
    page = random.Random(0).randbytes(300_000)  # incompressible: ~5 reads of 64 KiB
    sockets["reply"] = reply(gzip.compress(page), "Content-Encoding: gzip")
    async with httpx.AsyncClient() as http:
        assert (await safe_get(http, "https://feeds.example/rss")).content == page


async def test_stacked_gzip_bomb_refused_without_decoding(dns, sockets, gzip_bomb):
    bomb = gzip.compress(gzip_bomb)
    assert len(bomb) < 1000  # 64 MiB once both layers are undone
    sockets["reply"] = reply(bomb, "Content-Encoding: gzip, gzip")
    async with httpx.AsyncClient() as http:
        with heap_growth() as peak, pytest.raises(UnsafeURL, match="Content-Encoding"):
            await safe_get(http, "https://feeds.example/rss")
    assert peak[0] < 8 << 20


async def test_gzip_bomb_decoded_only_up_to_the_limit(dns, sockets, gzip_bomb):
    sockets["reply"] = reply(gzip_bomb, "Content-Encoding: gzip")
    async with httpx.AsyncClient() as http:
        with heap_growth() as peak, pytest.raises(TooLarge):
            await safe_get(http, "https://feeds.example/rss", max_bytes=1 << 20)
    # httpx's own decoder would inflate the whole 64 KB read: 64 MiB at once
    assert peak[0] < 8 << 20


async def test_gzip_body_decoding_past_the_limit_refused(dns, sockets):
    sockets["reply"] = reply(gzip.compress(bytes(1001)), "Content-Encoding: gzip")
    async with httpx.AsyncClient() as http:
        with pytest.raises(TooLarge):
            await safe_get(http, "https://feeds.example/rss", max_bytes=1000)
        sockets["reply"] = reply(gzip.compress(bytes(1000)), "Content-Encoding: gzip")
        fetched = await safe_get(http, "https://feeds.example/rss", max_bytes=1000)
        assert fetched.content == bytes(1000)


async def test_bytes_received_count_even_when_they_decode_to_little(dns, sockets):
    # data after the gzip stream is never decoded, but it still had to be received
    sockets["reply"] = reply(gzip.compress(b"ok") + bytes(2000), "Content-Encoding: gzip")
    async with httpx.AsyncClient() as http:
        with pytest.raises(TooLarge):
            await safe_get(http, "https://feeds.example/rss", max_bytes=2000)
        fetched = await safe_get(http, "https://feeds.example/rss", max_bytes=3000)
        assert fetched.content == b"ok"


@pytest.mark.parametrize(
    "headers",
    [
        ("Content-Encoding: gzip, gzip",),
        ("Content-Encoding: gzip", "Content-Encoding: gzip"),
        ("Content-Encoding: deflate, gzip",),
        ("Content-Encoding: br",),
        ("Content-Encoding: zstd",),
        ("Content-Encoding: compress",),
    ],
)
async def test_other_or_stacked_encodings_refused(dns, sockets, headers):
    sockets["reply"] = reply(gzip.compress(gzip.compress(PAGE)), *headers)
    async with httpx.AsyncClient() as http:
        with pytest.raises(UnsafeURL, match="Content-Encoding"):
            await safe_get(http, "https://feeds.example/rss")


async def test_corrupt_gzip_is_a_decoding_error(dns, sockets):
    sockets["reply"] = reply(b"not gzip at all", "Content-Encoding: gzip")
    async with httpx.AsyncClient() as http:
        with pytest.raises(httpx.DecodingError):
            await safe_get(http, "https://feeds.example/rss")


async def test_empty_not_modified_may_claim_any_encoding(dns, sockets):
    sockets["reply"] = b"HTTP/1.1 304 Not Modified\r\nContent-Encoding: br\r\n\r\n"
    async with httpx.AsyncClient() as http:
        fetched = await safe_get(http, "https://feeds.example/rss")
    assert (fetched.status_code, fetched.content) == (304, b"")
