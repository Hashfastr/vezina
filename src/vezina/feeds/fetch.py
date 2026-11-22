"""Fetch and parse RSS/Atom feeds into plain `FeedEntry` values.

X/Twitter accounts are consumed through any RSS bridge, so every feed is just
RSS or Atom here. Parsing is pure; `fetch_feed` is the only network call and
uses conditional GET so unchanged feeds cost a 304.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

import feedparser
import httpx

from vezina.feeds.safe_http import safe_get

SUMMARY_MAX = 300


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
        entries=await asyncio.to_thread(parse_feed, resp.content),  # CPU-bound
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
    )
