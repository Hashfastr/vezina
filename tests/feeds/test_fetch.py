import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from tests.conftest import FIXTURES
from vezina.feeds.fetch import (
    BACKFILL_PAGES,
    NHL_POLL_LIMIT,
    NHL_STORIES_LIMIT,
    FeedEntry,
    fetch_feed,
    fetch_since,
    is_nhl_stories,
    nhl_news_url,
    nhl_next_url,
    nhl_oldest_listed,
    parse_content,
    parse_feed,
    parse_nhl_stories,
    poll_url,
    strip_html,
    truncate,
)
from vezina.nhl.teams import team

RSS = (FIXTURES / "feeds" / "rss.xml").read_bytes()
ATOM = (FIXTURES / "feeds" / "atom.xml").read_bytes()
NHL_STORIES = (FIXTURES / "feeds" / "nhl_stories.json").read_bytes()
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


# --- NHL.com stories ------------------------------------------------------------


def test_nhl_news_url():
    url = nhl_news_url(team("MTL"))
    assert url.startswith("https://forge-dapi.d3.nhle.com/v2/content/en-us/stories?")
    assert "tags.slug=teamid-8" in url
    assert is_nhl_stories(url)
    assert not is_nhl_stories(URL)


def test_parse_nhl_stories():
    entries = parse_nhl_stories(NHL_STORIES)
    dates = [e.published for e in entries]
    assert None not in dates
    assert dates == sorted((d for d in dates if d), reverse=True)
    first, practice = entries[0], entries[1]
    assert first.id == "7b35c73c-3390-4016-b288-47b711966f6e"
    assert first.title == "Fantasy spin: Larkin has high ceiling after trade to Canadiens"
    # league stories live under /news, team stories under the team's site
    assert first.link == (
        "https://www.nhl.com/news/nhl-fantasy-hockey-spin-dylan-larkin-montreal-canadiens-trade-2026"
    )
    assert practice.link == (
        "https://www.nhl.com/canadiens/news/lines-and-defense-pairings-at-practice-nov-24"
    )
    assert first.published == datetime(2026, 11, 24, 21, 3, 36, 321000, tzinfo=UTC)
    assert first.image_url == (
        "https://media.d3.nhle.com/image/private/t_ratio16_9-size40/prd/j3l5gj5ybxs8bkdk0l2x"
    )
    assert "\n" not in practice.summary and len(practice.summary) <= 300


def test_parse_nhl_story_fallbacks():
    content = (
        b'{"items": [{"slug": "s", "title": "T", "contentDate": "bad",'
        b' "context": {"slug": "teamid-999"}, "thumbnail": {"thumbnailUrl": "https://i/x"}},'
        b' {"title": "no slug"}, "junk"]}'
    )
    [entry] = parse_nhl_stories(content)
    assert (entry.id, entry.title, entry.published) == ("s", "T", None)
    assert entry.link == "https://www.nhl.com/news/s"  # unknown team id
    assert entry.image_url == "https://i/x"


def test_parse_nhl_story_with_malformed_fields_keeps_the_rest():
    content = b'{"items": [{"slug": "s", "context": "teamid-8", "thumbnail": "https://i/x"}]}'
    [entry] = parse_nhl_stories(content)
    assert entry.link == "https://www.nhl.com/news/s" and entry.image_url is None


def test_an_impossible_date_leaves_the_entry_undated_not_the_feed_broken():
    rss = (
        b'<rss version="2.0"><channel>'
        b"<item><title>bad</title><guid>1</guid><pubDate>0000-01-01T00:00:00Z</pubDate></item>"
        b"<item><title>good</title><guid>2</guid>"
        b"<pubDate>Tue, 24 Nov 2026 10:00:00 GMT</pubDate></item>"
        b"</channel></rss>"
    )
    good, bad = parse_feed(rss)
    assert (good.title, bad.title, bad.published) == ("good", "bad", None)


@pytest.mark.parametrize("content", [b"[]", b'{"error": 1}', b"<rss/>"])
def test_parse_nhl_stories_rejects_other_content(content):
    with pytest.raises(ValueError):
        parse_nhl_stories(content)


def test_parse_content_dispatches_on_url():
    assert len(parse_content(nhl_news_url(team("MTL")), NHL_STORIES)) == 3
    assert len(parse_content(URL, RSS)) == 4


def test_parse_content_strict_rejects_what_is_not_a_feed():
    page = b"<html><body>not a feed</body></html>"
    assert parse_content(URL, page) == []
    with pytest.raises(ValueError):
        parse_content(URL, page, strict=True)
    empty = b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'
    assert parse_content(URL, empty, strict=True) == []  # an empty feed is still a feed
    with pytest.raises(ValueError):
        parse_content(nhl_news_url(team("MTL")), b"{}")


def test_poll_url_asks_nhl_for_fewer_stories():
    url = nhl_news_url(team("MTL"))
    assert url.endswith("$limit=20")  # stored URLs identify feeds: unchanged
    assert poll_url(url) == url.replace("$limit=20", f"$limit={NHL_POLL_LIMIT}")
    small = url.replace("$limit=20", "$limit=3")
    assert poll_url(small) == small  # never raised
    reordered = "https://forge-dapi.d3.nhle.com/v2/content/en-us/stories?$limit=50&tags.slug=x"
    assert poll_url(reordered) == reordered.replace("50", str(NHL_POLL_LIMIT))
    assert poll_url(URL + "?$limit=50") == URL + "?$limit=50"  # not NHL.com


@respx.mock
async def test_fetch_nhl_stories():
    url = nhl_news_url(team("MTL"))
    respx.get(url__startswith="https://forge-dapi.d3.nhle.com/").mock(
        return_value=httpx.Response(200, content=NHL_STORIES)
    )
    async with httpx.AsyncClient() as http:
        result = await fetch_feed(http, url)
    assert len(result.entries) == 3


# --- backfill fetch ----------------------------------------------------------------


def stories_page(day_hours, next_url=None, featured=()):
    """An NHL.com stories page with one story per hour offset back from T
    (those in `featured` flagged featured, as NHL.com pins them first)."""
    items = [
        {
            "_entityId": f"e{h}",
            "slug": f"s{h}",
            "headline": f"h{h}",
            "contentDate": (T - timedelta(hours=h)).isoformat(),
            "context": {"slug": "nhl"},
            "featured": 1 if h in featured else 0,
        }
        for h in day_hours
    ]
    pagination = {"nextUrl": next_url} if next_url else {}
    return json.dumps({"pagination": pagination, "items": items}).encode()


T = datetime(2026, 11, 25, 12, tzinfo=UTC)
PAGE2 = "https://forge-dapi.d3.nhle.com/v2/content/en-us/stories?tags.slug=teamid-8&$skip=20"


def test_nhl_next_url():
    assert nhl_next_url(stories_page([1], PAGE2)) == PAGE2
    assert nhl_next_url(stories_page([1], "https://evil.example/x")) is None
    assert nhl_next_url(stories_page([1])) is None
    assert nhl_next_url(b"not json") is None


def test_nhl_oldest_listed_ignores_featured_stories():
    assert nhl_oldest_listed(stories_page([2000, 1, 20], featured=[2000])) == T - timedelta(
        hours=20
    )
    assert nhl_oldest_listed(stories_page([2000], featured=[2000])) is None
    assert nhl_oldest_listed(stories_page([])) is None
    assert nhl_oldest_listed(b"not json") is None
    assert nhl_oldest_listed(b"{}") is None


def test_backfill_pages_fit_nhl_max_items():
    max_items = json.loads(NHL_STORIES)["pagination"]["maxItems"]
    assert max_items == BACKFILL_PAGES * NHL_STORIES_LIMIT


@respx.mock
async def test_fetch_since_pages_back_until_the_window_is_covered():
    url = nhl_news_url(team("MTL"))
    first = respx.get(url__regex=r".*\$limit=20$").mock(
        return_value=httpx.Response(200, content=stories_page([1, 20], PAGE2))
    )
    second = respx.get(url__regex=r".*\$skip=20$").mock(
        return_value=httpx.Response(200, content=stories_page([40, 80], PAGE2 + "0"))
    )
    async with httpx.AsyncClient() as http:
        window = await fetch_since(http, url, T - timedelta(hours=50))
    assert [e.id for e in window.in_window] == ["e1", "e20", "e40"]  # newest first
    assert [e.id for e in window.all_entries] == ["e1", "e20", "e40", "e80"]  # e80: too old
    assert first.call_count == 1 and second.call_count == 1  # stopped once past `since`


@respx.mock
async def test_fetch_since_pages_past_an_old_featured_story():
    url = nhl_news_url(team("MTL"))
    # page 1 opens with a months-old featured story, as NHL.com pins them
    first = respx.get(url__regex=r".*\$limit=20$").mock(
        return_value=httpx.Response(
            200, content=stories_page([3000, 1, 20], PAGE2, featured=[3000])
        )
    )
    second = respx.get(url__regex=r".*\$skip=20$").mock(
        return_value=httpx.Response(200, content=stories_page([40, 80]))
    )
    async with httpx.AsyncClient() as http:
        window = await fetch_since(http, url, T - timedelta(hours=50))
    assert first.call_count == 1 and second.call_count == 1
    assert [e.id for e in window.in_window] == ["e1", "e20", "e40"]
    assert "e3000" in {e.id for e in window.all_entries}


@respx.mock
async def test_fetch_since_keeps_a_featured_story_inside_the_window():
    url = nhl_news_url(team("MTL"))
    respx.get(url__startswith="https://forge-dapi.d3.nhle.com/").mock(
        return_value=httpx.Response(200, content=stories_page([2, 1, 90], PAGE2, featured=[2]))
    )
    async with httpx.AsyncClient() as http:
        window = await fetch_since(http, url, T - timedelta(hours=50))
    assert [e.id for e in window.in_window] == ["e1", "e2"]


@respx.mock
async def test_fetch_since_stops_at_max_pages():
    url = nhl_news_url(team("MTL"))
    route = respx.get(url__startswith="https://forge-dapi.d3.nhle.com/").mock(
        return_value=httpx.Response(200, content=stories_page([1], PAGE2))
    )
    async with httpx.AsyncClient() as http:
        await fetch_since(http, url, T - timedelta(days=30), max_pages=3)
    assert route.call_count == 3


@respx.mock
async def test_fetch_since_rss_reads_once_and_drops_old_and_undated():
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    async with httpx.AsyncClient() as http:
        everything = await fetch_since(http, URL, datetime(2000, 1, 1, tzinfo=UTC))
        none = await fetch_since(http, URL, datetime(2100, 1, 1, tzinfo=UTC))
    assert everything.in_window and all(e.published for e in everything.in_window)
    assert none.in_window == []
    # everything listed is still handed back (undated too), to be marked seen
    assert len(none.all_entries) == len(parse_feed(RSS)) > len(everything.in_window)
