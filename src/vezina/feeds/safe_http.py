"""Fetch user-supplied feed URLs without exposing the bot's network.

Anyone with Manage Server can subscribe a URL, so every request (and every
redirect hop) must go to a public address: not localhost, the LAN, or cloud
metadata (169.254.169.254). Responses are capped in size and in total time,
so a huge or slow-drip feed can't exhaust memory or hang the poll loop.

Residual risk: the host is resolved here and again by httpx when connecting, so
a DNS answer that changes in between (rebinding) isn't caught.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

MAX_BYTES = 5 * 1024 * 1024
DEADLINE_SECONDS = 30.0
MAX_REDIRECTS = 5


class UnsafeURL(httpx.HTTPError):
    """The URL (or a redirect) points somewhere the bot must not fetch."""


class TooLarge(httpx.HTTPError):
    """The response body exceeded MAX_BYTES."""


@dataclass(frozen=True)
class Fetched:
    status_code: int
    headers: httpx.Headers
    content: bytes


async def resolve_host(host: str, port: int) -> list[str]:
    """Every address `host` resolves to (tests replace this: no network)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def check_public(url: str) -> None:
    """Raise UnsafeURL unless `url` is http(s) to a host whose addresses are all public."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeURL("only http(s) URLs with a host are allowed")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = await resolve_host(parsed.hostname, port)
    except OSError as exc:
        raise UnsafeURL(f"can't resolve {parsed.hostname}") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if not ip.is_global:
            raise UnsafeURL(f"{parsed.hostname} is not a public address")


async def safe_get(
    http: httpx.AsyncClient, url: str, headers: dict | None = None, max_bytes: int | None = None
) -> Fetched:
    """GET following redirects by hand (each hop checked), body capped (MAX_BYTES
    unless `max_bytes`), whole exchange bounded by DEADLINE_SECONDS. Raises httpx
    errors (UnsafeURL, TooLarge) or TimeoutError."""
    limit = max_bytes or MAX_BYTES
    async with asyncio.timeout(DEADLINE_SECONDS):
        for _ in range(MAX_REDIRECTS + 1):
            await check_public(url)
            async with http.stream("GET", url, headers=headers, follow_redirects=False) as resp:
                if resp.is_redirect and "location" in resp.headers:
                    url = urljoin(url, resp.headers["location"])
                    continue
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > limit:
                        raise TooLarge(f"larger than {limit // (1024 * 1024)} MB")
                if resp.status_code != 304:
                    resp.raise_for_status()
                return Fetched(resp.status_code, resp.headers, bytes(body))
    raise UnsafeURL("too many redirects")
