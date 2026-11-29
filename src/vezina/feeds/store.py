"""Feed subscriptions and seen-entry bookkeeping over the `feeds`/`feed_seen` tables."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from vezina.db import Database, Row
from vezina.feeds.fetch import FeedEntry, fetch_feed, poll_url


@dataclass(frozen=True)
class Feed:
    id: int
    url: str
    channel_id: int
    team: str | None
    etag: str | None
    last_modified: str | None

    @classmethod
    def from_row(cls, row: Row) -> Feed:
        return cls(
            id=row["id"],
            url=row["url"],
            channel_id=row["channel_id"],
            team=row["team"],
            etag=row["etag"],
            last_modified=row["last_modified"],
        )


async def add_feed(db: Database, url: str, channel_id: int, team: str | None = None) -> int:
    """Subscribe `channel_id` to `url`; returns the new feed id.

    Raises sqlite3.IntegrityError if the channel already has this URL.
    """
    return await db.execute(
        "INSERT INTO feeds (url, channel_id, team) VALUES (?, ?, ?)", (url, channel_id, team)
    )


async def set_channel(db: Database, feed_id: int, channel_id: int) -> bool:
    """Point a feed at `channel_id`. If that channel already has a feed with the
    same URL, this one is a stale duplicate: it is deleted and False returned."""
    async with db.transaction():
        duplicate = await db.fetchone(
            "SELECT other.id FROM feeds AS other JOIN feeds AS this ON other.url = this.url"
            " WHERE this.id = ? AND other.channel_id = ? AND other.id != this.id",
            (feed_id, channel_id),
        )
        if duplicate is not None:
            await db.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))
            return False
        await db.execute("UPDATE feeds SET channel_id = ? WHERE id = ?", (channel_id, feed_id))
    return True


async def remove_feed(db: Database, feed_id: int) -> bool:
    """Delete a feed (its seen rows cascade). Returns False if it did not exist."""
    return await db.execute_count("DELETE FROM feeds WHERE id = ?", (feed_id,)) > 0


async def list_feeds(db: Database, channel_id: int | None = None) -> list[Feed]:
    """All feeds, or only those posting to `channel_id`, ordered by id."""
    if channel_id is None:
        rows = await db.fetchall("SELECT * FROM feeds ORDER BY id")
    else:
        rows = await db.fetchall(
            "SELECT * FROM feeds WHERE channel_id = ? ORDER BY id", (channel_id,)
        )
    return [Feed.from_row(r) for r in rows]


async def update_cache(
    db: Database, feed_id: int, etag: str | None, last_modified: str | None
) -> None:
    """Store the HTTP cache validators for the next conditional GET."""
    await db.execute(
        "UPDATE feeds SET etag = ?, last_modified = ? WHERE id = ?",
        (etag, last_modified, feed_id),
    )


SEEN_KEEP = 1000  # remembered entry ids per feed


async def _insert_seen(db: Database, feed_id: int, entries: Sequence[FeedEntry]) -> None:
    """Record `entries` (newest first) as seen, keeping the newest SEEN_KEEP ids."""
    # insert oldest first so the newest entry gets the highest rowid: the trim
    # below keeps the highest rowids
    await db.executemany(
        "INSERT OR IGNORE INTO feed_seen (feed_id, entry_id) VALUES (?, ?)",
        [(feed_id, e.id) for e in reversed(entries)],
    )
    # keep the newest SEEN_KEEP ids: far more than any feed lists at once, so an
    # entry still in the feed is never forgotten (and reposted)
    await db.execute(
        "DELETE FROM feed_seen WHERE feed_id = ? AND rowid NOT IN ("
        "SELECT rowid FROM feed_seen WHERE feed_id = ? ORDER BY rowid DESC LIMIT ?)",
        (feed_id, feed_id, SEEN_KEEP),
    )


async def mark_seen(db: Database, feed_id: int, entries: Sequence[FeedEntry]) -> None:
    """Record `entries` (newest first) as seen so polling won't post them."""
    if entries:
        async with db.transaction():
            await _insert_seen(db, feed_id, entries)


async def select_new(
    db: Database, feed_id: int, entries: Sequence[FeedEntry], first_run_limit: int = 1
) -> list[FeedEntry]:
    """Return unseen entries oldest first and mark them seen.

    `entries` is expected newest first (as `parse_feed` returns). On a feed's
    first run (nothing seen yet) every entry is marked seen but only the newest
    `first_run_limit` are returned, so adding a feed doesn't flood the channel.
    """
    async with db.transaction():
        # read and write in one transaction: two polls of the same feed can't
        # both see an entry as new (and post it twice)
        rows = await db.fetchall("SELECT entry_id FROM feed_seen WHERE feed_id = ?", (feed_id,))
        seen = {r["entry_id"] for r in rows}
        first_run = not seen
        unseen: list[FeedEntry] = []
        for entry in entries:
            if entry.id not in seen:
                seen.add(entry.id)
                unseen.append(entry)
        if not unseen:
            return []
        await _insert_seen(db, feed_id, unseen)
    if first_run:
        unseen = unseen[:first_run_limit]
    return list(reversed(unseen))


# how long a channel remembers a posted headline: NHL.com's second copy of a
# recap follows within hours; the same headline for a different story (a
# matchup's "projected lineups") comes weeks later
TITLE_WINDOW = timedelta(hours=48)


async def recent_titles(db: Database, channel_id: int, now: datetime) -> set[str]:
    """Headline keys (see render.title_key) `channel_id` showed within TITLE_WINDOW."""
    rows = await db.fetchall(
        "SELECT title_key, posted_at FROM feed_posted WHERE channel_id = ?", (channel_id,)
    )
    since = now - TITLE_WINDOW
    return {r["title_key"] for r in rows if datetime.fromisoformat(r["posted_at"]) > since}


async def record_title(db: Database, channel_id: int, key: str, now: datetime) -> None:
    """Remember that `channel_id` showed headline `key` at `now`; forget expired ones."""
    async with db.transaction():
        await db.execute(
            "INSERT INTO feed_posted (channel_id, title_key, posted_at) VALUES (?, ?, ?) "
            "ON CONFLICT (channel_id, title_key) DO UPDATE SET posted_at = excluded.posted_at",
            (channel_id, key, now.isoformat()),
        )
        await db.execute(
            "DELETE FROM feed_posted WHERE julianday(posted_at) < julianday(?)",
            ((now - TITLE_WINDOW).isoformat(),),
        )


async def poll_feed(db: Database, http: httpx.AsyncClient, feed: Feed) -> list[FeedEntry]:
    """Fetch `feed` (at its `poll_url`), persist its cache validators and return
    new entries to post."""
    result = await fetch_feed(http, poll_url(feed.url), feed.etag, feed.last_modified)
    if result.status == 304:
        return []
    if (result.etag, result.last_modified) != (feed.etag, feed.last_modified):
        await update_cache(db, feed.id, result.etag, result.last_modified)
    return await select_new(db, feed.id, result.entries)
