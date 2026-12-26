"""Fetch user-supplied feed URLs without exposing the bot's network.

Anyone with Manage Server can subscribe a URL, so every request (and every
redirect hop) must go to a public address: not localhost, the LAN, or cloud
metadata (169.254.169.254). Responses are capped in size and in total time,
so a huge or slow-drip feed can't exhaust memory or hang the poll loop.

Compression bombs: the cap counts the bytes received and the bytes decoded. We
ask for no compression and undo at most one gzip/deflate layer ourselves
(`_Inflater`), never decoding past the cap; httpx's own decoding inflates each
network read whole and stacks layers (`gzip, gzip`), so 269 bytes could become
64 MiB in one synchronous call before any size check ran.

DNS rebinding: each hop's host is resolved and checked once, and the TCP
connection is made only to those checked addresses (`_PinnedBackend`), tried in
resolver order until one connects (so a host whose IPv6 address is unreachable
from here still works over IPv4, and the reverse). The URL is left alone, so the
Host header, TLS SNI and certificate verification all still use the hostname.

Connection reuse: inside `async with reuse_connections():` the `safe_get`
calls of that task share one pinned pool, so a run of fetches to one host (32
NHL.com feeds) pays for DNS checks but not a TCP + TLS handshake each. Every
hop is still checked and pinned before its request; a pooled connection was
itself made to a checked address, with the certificate verified for the host.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import ipaddress
import socket
import ssl
import zlib
from collections.abc import AsyncIterator, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, cast

import httpcore
import httpx

USER_AGENT = "Vezina Discord bot"  # what the bot's feed and GIF clients send
MAX_BYTES = 5 * 1024 * 1024
DEADLINE_SECONDS = 30.0
MAX_REDIRECTS = 5
DEFAULT_PORTS = {"http": 80, "https": 443}
# Content-Encoding -> zlib wbits ("deflate" may also arrive raw: see _Inflater)
INFLATABLE = {"gzip": zlib.MAX_WBITS | 16, "x-gzip": zlib.MAX_WBITS | 16, "deflate": zlib.MAX_WBITS}

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")  # SIIT (RFC 2765)


class UnsafeURL(httpx.HTTPError):
    """The URL (or a redirect) points somewhere the bot must not fetch, or the
    body uses a Content-Encoding the bot won't decode."""


class TooLarge(httpx.HTTPError):
    """The response body (as received or as decoded) exceeded MAX_BYTES."""


@dataclass(frozen=True)
class Fetched:
    status_code: int
    headers: httpx.Headers
    content: bytes


async def resolve_host(host: str, port: int) -> list[str]:
    """Every address `host` resolves to (tests replace this: no network)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv4 addresses an IPv6 address carries (and may be routed to)."""
    found: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped:
        found.append(ip.ipv4_mapped)
    if ip in _IPV4_COMPATIBLE or ip in _NAT64 or ip in _IPV4_TRANSLATED:
        # ::a.b.c.d, 64:ff9b::a.b.c.d, ::ffff:0:a.b.c.d
        found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip.sixtofour:
        found.append(ip.sixtofour)
    if ip.teredo:
        found.extend(ip.teredo)  # (server, client)
    return found


def is_public(address: str) -> bool:
    """True for a globally routable unicast address, including any IPv4
    embedded in IPv6. `is_global` alone lets through multicast and IPv6
    site-local (fec0::/10, deprecated but still routed inside some networks)."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if not ip.is_global or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return not ip.is_site_local and all(
            v4.is_global and not v4.is_multicast for v4 in _embedded_ipv4(ip)
        )
    return True


def _origin(url: str) -> tuple[str, int]:
    """(host, port) as httpcore will connect to them; UnsafeURL if not http(s)."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise UnsafeURL("invalid URL") from exc
    if parsed.scheme not in DEFAULT_PORTS or not parsed.raw_host:
        raise UnsafeURL("only http(s) URLs with a host are allowed")
    port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    if not 0 < port <= 65535:
        raise UnsafeURL("invalid port")
    return parsed.raw_host.decode("ascii"), port


async def check_public(url: str) -> tuple[str, ...]:
    """Raise UnsafeURL unless `url` is http(s) to a host whose addresses are all
    public; return those addresses (resolver order, no duplicates) to connect to."""
    host, port = _origin(url)
    try:
        addresses = await resolve_host(host, port)
    except (OSError, UnicodeError) as exc:  # UnicodeError: IDNA-invalid host (a..b)
        raise UnsafeURL(f"can't resolve {host}") from exc
    if not addresses:
        raise UnsafeURL(f"can't resolve {host}")
    for address in addresses:
        if not is_public(address):
            raise UnsafeURL(f"{host} is not a public address")
    return tuple(dict.fromkeys(a.split("%", 1)[0] for a in addresses))


def _inner_backend() -> httpcore.AsyncNetworkBackend:
    """The real socket backend (tests replace this: no network)."""
    # cast: httpcore types AnyIOBackend via an import-guard stub pyright picks up
    return cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects each (host, port) only to the addresses `check_public` approved,
    trying them in order until one connects."""

    def __init__(self) -> None:
        self.pins: dict[tuple[str, int], tuple[str, ...]] = {}
        self._inner = _inner_backend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = self.pins.get((host, port))
        if not addresses:
            raise UnsafeURL(f"{host}:{port} was not checked")
        error: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc  # unreachable (e.g. no IPv6 route): try the next one
        assert error is not None
        raise error

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise UnsafeURL("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@functools.cache
def _ssl_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()


def _pinned_client(backend: _PinnedBackend) -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(verify=_ssl_context())
    # httpx has no public hook for the network backend; swap in a pool using ours
    transport._pool = httpcore.AsyncConnectionPool(  # pyright: ignore[reportAttributeAccessIssue]
        ssl_context=_ssl_context(), network_backend=backend
    )
    return httpx.AsyncClient(transport=transport, trust_env=False)


@dataclass(frozen=True)
class _Pool:
    backend: _PinnedBackend
    client: httpx.AsyncClient


_shared: ContextVar[_Pool | None] = ContextVar("safe_http_pool", default=None)


@contextlib.asynccontextmanager
async def reuse_connections() -> AsyncIterator[None]:
    """`safe_get` calls inside this block (in this task) share one pinned
    connection pool, closed on exit. Nested blocks use the outer pool."""
    if _shared.get() is not None:
        yield
        return
    backend = _PinnedBackend()
    async with _pinned_client(backend) as client:
        token = _shared.set(_Pool(backend, client))
        try:
            yield
        finally:
            _shared.reset(token)


async def safe_get(
    http: httpx.AsyncClient, url: str, headers: dict | None = None, max_bytes: int | None = None
) -> Fetched:
    """GET following redirects by hand (each hop checked), body capped as received
    and as decoded (MAX_BYTES unless `max_bytes`), whole exchange bounded by
    DEADLINE_SECONDS. Raises httpx errors (UnsafeURL, TooLarge, DecodingError) or
    TimeoutError.

    `http` supplies request defaults (headers, timeout); the request itself goes
    through a private transport that connects only to the checked addresses
    (shared within `reuse_connections`, else one per call)."""
    async with asyncio.timeout(DEADLINE_SECONDS):
        if (pool := _shared.get()) is not None:
            return await _get(pool, http, url, headers, max_bytes or MAX_BYTES)
        backend = _PinnedBackend()
        async with _pinned_client(backend) as client:
            return await _get(_Pool(backend, client), http, url, headers, max_bytes or MAX_BYTES)


async def _get(
    pool: _Pool, http: httpx.AsyncClient, url: str, headers: dict | None, limit: int
) -> Fetched:
    for _ in range(MAX_REDIRECTS + 1):
        pool.backend.pins[_origin(url)] = await check_public(url)
        request = http.build_request("GET", url, headers=headers)
        request.headers["Accept-Encoding"] = "identity"
        resp = await pool.client.send(request, stream=True)
        try:
            if resp.is_redirect and "location" in resp.headers:
                url = str(resp.url.join(resp.headers["location"]))
                continue
            body = await _read_body(resp, limit)
            if resp.status_code != 304:
                resp.raise_for_status()
            return Fetched(resp.status_code, resp.headers, body)
        finally:
            await resp.aclose()
    raise UnsafeURL("too many redirects")


async def _read_body(resp: httpx.Response, limit: int) -> bytes:
    """`resp`'s body with its Content-Encoding undone; TooLarge if more than
    `limit` bytes arrive or would be decoded."""
    received = 0
    body = bytearray()
    inflater: _Inflater | None = None
    async for chunk in resp.aiter_raw():  # not aiter_bytes: see the module docstring
        received += len(chunk)
        if received > limit:
            raise TooLarge(_too_large(limit))
        if inflater is None:  # at the first byte: an empty 304 may claim any encoding
            inflater = _Inflater(resp.headers)
        inflater.decode(chunk, body, limit)
    return bytes(body)


def _too_large(limit: int) -> str:
    return f"larger than {limit // (1024 * 1024)} MB"


class _Inflater:
    """Undoes identity or one gzip/deflate layer, decoding at most `limit` + 1
    bytes in total. Anything else (br, zstd, unknown, or stacked layers such as
    `gzip, gzip`) is refused with UnsafeURL: we asked for identity."""

    def __init__(self, headers: httpx.Headers) -> None:
        codings = [
            coding
            for value in headers.get_list("content-encoding", split_commas=True)
            if (coding := value.strip().lower()) not in ("", "identity")
        ]
        if len(codings) > 1 or (codings and codings[0] not in INFLATABLE):
            raise UnsafeURL(f"unsupported Content-Encoding {', '.join(codings)[:40]!r}")
        self._identity = not codings
        self._zlib = zlib.decompressobj(INFLATABLE[codings[0]] if codings else zlib.MAX_WBITS)
        # "deflate" means zlib-wrapped, but some servers send raw deflate: like
        # httpx's DeflateDecoder, retry as raw if the first data isn't zlib
        self._raw_deflate_fallback = codings == ["deflate"]

    def decode(self, data: bytes, body: bytearray, limit: int) -> None:
        """Append `data`, decoded, to `body`; TooLarge once `body` passes `limit`."""
        if self._identity:
            body += data
            return
        while data:
            # max_length caps this call's output just past the limit (it is >= 1;
            # 0 would mean no cap), so a bomb is never inflated whole
            body += self._decompress(data, limit - len(body) + 1)
            if len(body) > limit:
                raise TooLarge(_too_large(limit))
            data = self._zlib.unconsumed_tail

    def _decompress(self, data: bytes, max_length: int) -> bytes:
        raw_deflate_fallback, self._raw_deflate_fallback = self._raw_deflate_fallback, False
        try:
            return self._zlib.decompress(data, max_length)
        except zlib.error as exc:
            if not raw_deflate_fallback:
                raise httpx.DecodingError(str(exc)) from exc
            self._zlib = zlib.decompressobj(-zlib.MAX_WBITS)
            return self._decompress(data, max_length)
