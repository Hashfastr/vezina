"""Fetch and parse RSS/Atom feeds into plain `FeedEntry` values.

X/Twitter accounts are consumed through any RSS bridge, so most feeds are RSS
or Atom. NHL.com publishes no RSS; its team news comes from the JSON content
API behind nhl.com (`nhl_news_url`), parsed by `parse_nhl_stories`. Parsing is
pure; `fetch_feed` is the only network call and uses conditional GET so
unchanged feeds cost a 304.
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
NHL_STORIES_LIMIT = 20
NHL_IMAGE_FORMAT = "t_ratio16_9-size40"  # 16:9, large enough for an embed image
BACKFILL_PAGES = 10  # NHL.com pages read back at most (20 stories each)


@dataclass(frozen=True)
class FeedEntry:
    id: str
    title: str
    link: str
    published: datetime | None
    summary: str
    image_url: str | None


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
    return datetime.fromtimestamp(calendar.timegm(parsed), UTC)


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


def parse_feed(content: bytes) -> list[FeedEntry]:
    """Parse RSS/Atom bytes into entries, newest first (undated entries last)."""
    entries = [_to_entry(raw) for raw in feedparser.parse(content).entries]
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(entries, key=lambda e: e.published or oldest, reverse=True)


def nhl_news_url(team: Team) -> str:
    """NHL.com's news stories tagged with `team`, newest first."""
    return f"{NHL_STORIES_URL}?tags.slug=teamid-{team.nhl_id}&$limit={NHL_STORIES_LIMIT}"


def is_nhl_stories(url: str) -> bool:
    return urlparse(url).hostname == urlparse(NHL_STORIES_URL).hostname


def _story_link(item: dict[str, Any]) -> str:
    """nhl.com URL of a story: team stories live under the team's site."""
    context = item.get("context") or {}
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
    thumb = item.get("thumbnail") or {}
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
    data = json.loads(content)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("not an NHL.com stories response")
    entries = [e for e in map(_story_entry, items) if e is not None]
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(entries, key=lambda e: e.published or oldest, reverse=True)


def parse_content(url: str, content: bytes) -> list[FeedEntry]:
    """Entries of the feed at `url`: NHL.com stories JSON or RSS/Atom."""
    return parse_nhl_stories(content) if is_nhl_stories(url) else parse_feed(content)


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


def nhl_next_url(content: bytes) -> str | None:
    """The next (older) page of an NHL.com stories response, if any."""
    try:
        data = json.loads(content)
    except ValueError:
        return None
    pagination = data.get("pagination") if isinstance(data, dict) else None
    url = pagination.get("nextUrl") if isinstance(pagination, dict) else None
    return url if isinstance(url, str) and is_nhl_stories(url) else None


async def fetch_since(
    http: httpx.AsyncClient, url: str, since: datetime, max_pages: int = BACKFILL_PAGES
) -> list[FeedEntry]:
    """Entries of the feed at `url` published at or after `since`, newest first.

    NHL.com stories are paged back until `since` (at most `max_pages` pages);
    an RSS/Atom feed only reaches as far back as it lists. Undated entries are
    left out: there is no telling whether they are in the window. httpx errors
    propagate.
    """
    entries: dict[str, FeedEntry] = {}
    page: str | None = url
    for _ in range(max_pages):
        if page is None:
            break
        resp = await safe_get(http, page)
        parsed = await asyncio.to_thread(parse_content, url, resp.content)
        for entry in parsed:
            entries.setdefault(entry.id, entry)
        dated = [e.published for e in parsed if e.published]
        if not is_nhl_stories(url) or not dated or min(dated) < since:
            break
        page = nhl_next_url(resp.content)
    found = [e for e in entries.values() if e.published and e.published >= since]
    return sorted(found, key=lambda e: e.published or since, reverse=True)
