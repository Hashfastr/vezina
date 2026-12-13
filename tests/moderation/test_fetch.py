import asyncio
import hashlib

import httpx
import pytest

from vezina.moderation import fetch
from vezina.moderation.fetch import AttachmentFetcher

BODY = bytes(range(256)) * 1000  # 256000 bytes


def fetcher(handler) -> AttachmentFetcher:
    return AttachmentFetcher(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_head_sends_a_range_request():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(206, content=BODY[:65536])

    head = await fetcher(handler).head("https://cdn.example/a.png")
    assert head == BODY[:65536]
    assert seen["range"] == "bytes=0-65535" and seen["accept-encoding"] == "identity"


async def test_head_cuts_a_server_ignoring_range():
    head = await fetcher(lambda r: httpx.Response(200, content=BODY)).head("https://x/a", 10)
    assert head == BODY[:10]


async def test_head_failure_is_unknown():
    assert await fetcher(lambda r: httpx.Response(404)).head("https://x/a") is None

    def boom(request):
        raise httpx.ConnectError("down")

    assert await fetcher(boom).head("https://x/a") is None


async def test_head_timeout_is_unknown(monkeypatch):
    monkeypatch.setattr(fetch, "SNIFF_SECONDS", 0.01)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, content=b"x")

    assert await fetcher(slow).head("https://x/a") is None


async def test_download_hashes_and_keeps_within_limit():
    f = fetcher(lambda r: httpx.Response(200, content=BODY))
    kept = await f.download("a.exe", "https://x/a", 1, keep=len(BODY))
    assert kept.data == BODY and kept.size == len(BODY)
    assert kept.sha256 == hashlib.sha256(BODY).hexdigest()
    big = await f.download("a.exe", "https://x/a", 1, keep=100)
    assert big.data is None and big.sha256 == kept.sha256 and big.size == len(BODY)


async def test_download_failure_and_too_big_to_hash(monkeypatch):
    failed = await fetcher(lambda r: httpx.Response(403)).download("a", "https://x/a", 9, 100)
    assert (failed.sha256, failed.data, failed.size) == ("", None, 9)
    monkeypatch.setattr(fetch, "HASH_MAX_BYTES", 1000)
    f = fetcher(lambda r: httpx.Response(200, content=BODY))
    huge = await f.download("a", "https://x/a", len(BODY), 100)
    assert huge.sha256 == "" and huge.data is None


async def test_download_all_gives_up_on_slow_files():
    async def handler(request):
        if request.url.path == "/slow":
            await asyncio.sleep(5)
        return httpx.Response(200, content=b"data")

    f = fetcher(handler)
    files = [("fast.exe", "https://x/fast", 4), ("slow.exe", "https://x/slow", 77)]
    results = await f.download_all(files, keep=100, seconds=0.2)
    assert [r.data for r in results] == [b"data", None]
    assert results[1].size == 77
    assert await f.download_all([], keep=1) == []
    await f.close()


@pytest.mark.parametrize("closed_twice", [True])
async def test_close_is_idempotent(closed_twice):
    f = AttachmentFetcher()
    assert isinstance(f.client, httpx.AsyncClient)
    await f.close()
    await f.close()
