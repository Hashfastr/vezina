import hashlib
from datetime import UTC, datetime

import httpx
import pytest
import respx

from tests.conftest import FIXTURES
from vezina.feeds.fetch import FeedEntry, fetch_feed, parse_feed, strip_html, truncate

RSS = (FIXTURES / "feeds" / "rss.xml").read_bytes()
ATOM = (FIXTURES / "feeds" / "atom.xml").read_bytes()
URL = "https://example.com/feed.xml"


def by_title(entries: list[FeedEntry]) -> dict[str, FeedEntry]:
    return {e.title: e for e in entries}


def test_strip_html():
    assert strip_html("<p>a <b>b</b></p><p>c&amp;d</p>") == "a b c&d"
    assert strip_html("line<br>break") == "line break"
    assert strip_html("  plain   text ") == "plain text"


def test_truncate():
    assert truncate("short", 10) == "short"
    out = truncate("one two three four", 10)
    assert out == "one two…"
    assert len(out) <= 10
    assert truncate("x" * 20, 10) == "x" * 9 + "…"


def test_parse_rss_order_and_ids():
    entries = parse_feed(RSS)
    assert [e.title for e in entries] == [
        "Newest story",
        "No guid story",
        "Older story",
        "Only a title",
    ]
    e = by_title(entries)
    assert e["Newest story"].id == "guid-newest"
    assert e["No guid story"].id == "https://example.com/no-guid"
    assert e["Only a title"].id == hashlib.sha256(b"Only a title").hexdigest()
    assert e["Only a title"].published is None
    assert e["Newest story"].published == datetime(2026, 11, 4, 12, tzinfo=UTC)


def test_parse_rss_summary_and_images():
    e = by_title(parse_feed(RSS))
    assert e["Older story"].summary == "Plain bold text & more"
    assert len(e["No guid story"].summary) <= 300
    assert e["No guid story"].summary.endswith("…")
    assert e["Newest story"].image_url == "https://example.com/newest.jpg"
    assert e["No guid story"].image_url == "https://example.com/thumb.jpg"
    assert e["Older story"].image_url == "https://example.com/older.jpg"
    assert e["Only a title"].image_url is None


def test_parse_atom():
    entries = parse_feed(ATOM)
    assert [e.id for e in entries] == ["urn:entry:2", "urn:entry:1"]
    first = entries[1]
    assert first.link == "https://example.org/1"
    assert first.summary == "Hello world"
    assert first.published == datetime(2026, 11, 1, 10, tzinfo=UTC)


def test_parse_garbage_is_empty():
    assert parse_feed(b"not a feed") == []


@respx.mock
async def test_fetch_sends_conditional_headers_and_returns_cache():
    route = respx.get(URL).mock(
        return_value=httpx.Response(
            200, content=RSS, headers={"ETag": '"v2"', "Last-Modified": "Thu, 05 Nov 2026"}
        )
    )
    async with httpx.AsyncClient() as http:
        result = await fetch_feed(http, URL, etag='"v1"', last_modified="Wed, 04 Nov 2026")
    sent = route.calls.last.request.headers
    assert sent["If-None-Match"] == '"v1"'
    assert sent["If-Modified-Since"] == "Wed, 04 Nov 2026"
    assert result.status == 200
    assert len(result.entries) == 4
    assert (result.etag, result.last_modified) == ('"v2"', "Thu, 05 Nov 2026")


@respx.mock
async def test_fetch_without_cache_sends_no_conditional_headers():
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=ATOM))
    async with httpx.AsyncClient() as http:
        result = await fetch_feed(http, URL)
    sent = route.calls.last.request.headers
    assert "If-None-Match" not in sent
    assert "If-Modified-Since" not in sent
    assert result.etag is None and result.last_modified is None


@respx.mock
async def test_fetch_304_keeps_cache_and_has_no_entries():
    respx.get(URL).mock(return_value=httpx.Response(304))
    async with httpx.AsyncClient() as http:
        result = await fetch_feed(http, URL, etag='"v1"', last_modified="lm")
    assert result.status == 304
    assert result.entries == []
    assert (result.etag, result.last_modified) == ('"v1"', "lm")


@respx.mock
async def test_fetch_error_raises():
    respx.get(URL).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as http:
        with pytest.raises(httpx.HTTPStatusError):
            await fetch_feed(http, URL)
