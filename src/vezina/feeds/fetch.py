"""Fetch and parse RSS/Atom feeds into plain `FeedEntry` values.

X/Twitter accounts are consumed through any RSS bridge, so most feeds are RSS
or Atom. NHL.com publishes no RSS; its team news comes from the JSON content
API behind nhl.com (`nhl_news_url`), parsed by `parse_nhl_stories`.

Parsing is pure. The network calls (all through `safe_http.safe_get`) are
`fetch_feed`, one poll of a feed (a conditional GET, so an unchanged RSS/Atom
feed costs a 304; the NHL.com API never answers 304), and `fetch_since`, which
reads a feed back over a time window for a backfill (paging NHL.com stories).
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import feedparser
import httpx

from vezina.feeds.safe_http import safe_get
from vezina.nhl.teams import BY_NHL_ID, Team

SUMMARY_MAX = 300

NHL_STORIES_URL = "https://forge-dapi.d3.nhle.com/v2/content/en-us/stories"
NHL_STORIES_LIMIT = 20  # per page; part of every stored NHL feed URL, so keep it
NHL_POLL_LIMIT = 10  # stories asked for per poll: a tick posts at most 5 anyway
NHL_IMAGE_FORMAT = "t_ratio16_9-size40"  # 16:9, large enough for an embed image
# NHL.com pages read back at most: the API lists only 100 stories
# (`pagination.maxItems`), i.e. 5 pages of NHL_STORIES_LIMIT
BACKFILL_PAGES = 5


@dataclass(frozen=True)
class FeedEntry:
    id: str
    title: str
    link: str
    published: datetime | None
    summary: str
    image_url: str | None


@dataclass(frozen=True)
class Window:
    """What `fetch_since` read: the entries inside the window and every entry
    parsed on the way (in or out of it, dated or not), both newest first."""

    in_window: list[FeedEntry]
    all_entries: list[FeedEntry]


@dataclass(frozen=True)
class FetchResult:
    status: int
    entries: list[FeedEntry]
    etag: str | None
    last_modified: str | None


_BREAKING_TAGS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}


class _TextExtractor(HTMLParser):
    """Collects text nodes; block-level tags become spaces so words don't merge."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _BREAKING_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        self.handle_starttag(tag, [])

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def strip_html(text: str) -> str:
    """Return the visible text of an HTML fragment with whitespace collapsed."""
    parser = _TextExtractor()
    parser.feed(text)
    parser.close()
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def truncate(text: str, limit: int = SUMMARY_MAX) -> str:
    """Cut `text` to at most `limit` chars on a word boundary, adding an ellipsis."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0] or text[: limit - 1]
    return cut.rstrip() + "…"


def _entry_id(raw: Any) -> str:
    entry_id = raw.get("id") or raw.get("link")
    if entry_id:
        return entry_id
    return hashlib.sha256(raw.get("title", "").encode()).hexdigest()


def _published(raw: Any) -> datetime | None:
    parsed = raw.get("published_parsed") or raw.get("updated_parsed")
    if not parsed:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(parsed), UTC)
    except (ValueError, OverflowError, OSError):  # e.g. year 0: undated, not a broken feed
        return None


def _image_url(raw: Any) -> str | None:
    for key in ("media_content", "media_thumbnail"):
        for media in raw.get(key) or []:
            if media.get("url"):
                return media["url"]
    for enclosure in raw.get("enclosures") or []:
        if enclosure.get("type", "").startswith("image/") and enclosure.get("href"):
            return enclosure["href"]
    return None


def _to_entry(raw: Any) -> FeedEntry:
    return FeedEntry(
        id=_entry_id(raw),
        title=strip_html(raw.get("title", "")),
        link=raw.get("link", ""),
        published=_published(raw),
        summary=truncate(strip_html(raw.get("summary", ""))),
        image_url=_image_url(raw),
    )


def _newest_first(entries: list[FeedEntry]) -> list[FeedEntry]:
    """`entries` newest first, undated ones last."""
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(entries, key=lambda e: e.published or oldest, reverse=True)


def parse_feed(content: bytes, strict: bool = False) -> list[FeedEntry]:
    """Parse RSS/Atom bytes into entries, newest first (undated entries last).

    With `strict`, raises ValueError if `content` isn't an RSS/Atom feed at all
    (an empty feed is fine); otherwise that just yields no entries.
    """
    parsed = feedparser.parse(content)
    if strict and not parsed.entries and not parsed.version:
        raise ValueError("not an RSS or Atom feed")
    return _newest_first([_to_entry(raw) for raw in parsed.entries])


def nhl_news_url(team: Team) -> str:
    """NHL.com's news stories tagged with `team`, newest first."""
    return f"{NHL_STORIES_URL}?tags.slug=teamid-{team.nhl_id}&$limit={NHL_STORIES_LIMIT}"


def is_nhl_stories(url: str) -> bool:
    return urlparse(url).hostname == urlparse(NHL_STORIES_URL).hostname


def poll_url(url: str) -> str:
    """The URL to poll the feed stored as `url`: NHL.com stories are asked for
    only NHL_POLL_LIMIT at a time (the stored URL, which identifies the feed,
    keeps its page size for backfills). Other feeds are polled as stored."""
    if not is_nhl_stories(url):
        return url

    def lower(match: re.Match[str]) -> str:
        return f"{match[1]}{min(int(match[2]), NHL_POLL_LIMIT)}"

    return re.sub(r"([?&]\$limit=)(\d+)(?=&|$)", lower, url)


def _story_link(item: dict[str, Any]) -> str:
    """nhl.com URL of a story: team stories live under the team's site."""
    context = item.get("context")
    context = context if isinstance(context, dict) else {}
    team_id = str(context.get("slug", "")).removeprefix("teamid-")
    team = BY_NHL_ID.get(int(team_id)) if team_id.isdigit() else None
    section = f"{team.site}/news" if team else "news"
    return f"https://www.nhl.com/{section}/{item['slug']}"


def _story_date(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _story_image(item: dict[str, Any]) -> str | None:
    thumb = item.get("thumbnail")
    if not isinstance(thumb, dict):
        return None
    template = thumb.get("templateUrl")
    if isinstance(template, str) and "{formatInstructions}" in template:
        return template.replace("{formatInstructions}", NHL_IMAGE_FORMAT)
    return thumb.get("thumbnailUrl") or None


def _story_entry(item: Any) -> FeedEntry | None:
    if not isinstance(item, dict) or not item.get("slug"):
        return None
    title = item.get("headline") or item.get("title") or ""
    return FeedEntry(
        id=str(item.get("_entityId") or item["slug"]),
        title=strip_html(str(title)),
        link=_story_link(item),
        published=_story_date(item.get("contentDate")),
        summary=truncate(strip_html(str(item.get("summary") or ""))),
        image_url=_story_image(item),
    )


def parse_nhl_stories(content: bytes) -> list[FeedEntry]:
    """Parse an NHL.com content-API stories response, newest first.

    Raises ValueError if `content` isn't one.
    """
    entries = [e for e in map(_story_entry, _nhl_items(json.loads(content))) if e is not None]
    return _newest_first(entries)


def _nhl_items(data: Any) -> list[Any]:
    """The `items` of a decoded NHL.com stories response; ValueError if none."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("not an NHL.com stories response")
    return items


def parse_content(url: str, content: bytes, strict: bool = False) -> list[FeedEntry]:
    """Entries of the feed at `url`: NHL.com stories JSON or RSS/Atom.

    Raises ValueError for content that isn't an NHL.com stories response (for
    an NHL.com URL), or with `strict` isn't an RSS/Atom feed.
    """
    if is_nhl_stories(url):
        return parse_nhl_stories(content)
    return parse_feed(content, strict=strict)


async def fetch_feed(
    http: httpx.AsyncClient,
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
) -> FetchResult:
    """Conditional GET of `url`. A 304 yields no entries and keeps the cache values.

    Network and non-2xx errors propagate as httpx exceptions; the caller logs them.
    """
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    resp = await safe_get(http, url, headers)
    if resp.status_code == 304:
        return FetchResult(304, [], etag, last_modified)
    return FetchResult(
        status=resp.status_code,
        entries=await asyncio.to_thread(parse_content, url, resp.content),  # CPU-bound
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
    )


def _json(content: bytes) -> Any:
    try:
        return json.loads(content)
    except ValueError:
        return None


def nhl_next_url(content: bytes) -> str | None:
    """The next (older) page of an NHL.com stories response, if any."""
    data = _json(content)
    pagination = data.get("pagination") if isinstance(data, dict) else None
    url = pagination.get("nextUrl") if isinstance(pagination, dict) else None
    return url if isinstance(url, str) and is_nhl_stories(url) else None


def nhl_oldest_listed(content: bytes) -> datetime | None:
    """Date of the oldest story an NHL.com stories page lists in date order,
    None if it lists none (or isn't one).

    Featured stories are left out: NHL.com pins them at the top of page 1
    whatever their age (one can be months old), so they say nothing about how
    far back the page reaches.
    """
    try:
        items = _nhl_items(_json(content))
    except ValueError:
        return None
    dates = [
        date
        for item in items
        if isinstance(item, dict) and not item.get("featured")
        if (date := _story_date(item.get("contentDate"))) is not None
    ]
    return min(dates, default=None)


async def fetch_since(
    http: httpx.AsyncClient, url: str, since: datetime, max_pages: int = BACKFILL_PAGES
) -> Window:
    """Read the feed at `url` back to `since`.

    `in_window` holds the entries published at or after `since`; undated ones
    are left out (there is no telling whether they are in the window).
    `all_entries` holds everything read, so the caller can mark it all seen.
    NHL.com stories are paged back until a page's dated (non-featured) stories
    reach past `since`, at most `max_pages` pages; an RSS/Atom feed only
    reaches as far back as it lists. httpx errors propagate.
    """
    entries: dict[str, FeedEntry] = {}
    page: str | None = url
    for _ in range(max_pages):
        if page is None:
            break
        resp = await safe_get(http, page)
        for entry in await asyncio.to_thread(parse_content, url, resp.content):
            entries.setdefault(entry.id, entry)
        if not is_nhl_stories(url):
            break
        oldest = nhl_oldest_listed(resp.content)
        if oldest is None or oldest < since:
            break
        page = nhl_next_url(resp.content)
    everything = _newest_first(list(entries.values()))
    found = [e for e in everything if e.published and e.published >= since]
    return Window(in_window=found, all_entries=everything)
