"""Feed subscriptions and seen-entry bookkeeping over the `feeds`/`feed_seen` tables,
and the #news-feed forwards (`news_feed_forwards`) deleted with their post."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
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


async def list_feeds(db: Database) -> list[Feed]:
    """All feeds, ordered by id."""
    rows = await db.fetchall("SELECT * FROM feeds ORDER BY id")
    return [Feed.from_row(r) for r in rows]


async def update_cache(
    db: Database, feed_id: int, etag: str | None, last_modified: str | None
) -> None:
    """Store the HTTP cache validators for the next conditional GET."""
    await db.execute(
        "UPDATE feeds SET etag = ?, last_modified = ? WHERE id = ?",
        (etag, last_modified, feed_id),
    )


# remembered entry ids per feed. Only a feed's newest SEEN_KEEP entries are
# considered (posted or marked seen): an id the feed still lists is never
# forgotten, else every poll would post it again
SEEN_KEEP = 1000
FIRST_RUN_POSTS = 1  # entries a newly added feed posts (see select_new)


async def _insert_seen(
    db: Database, feed_id: int, new: Sequence[FeedEntry], listed: set[str]
) -> None:
    """Record `new` (newest first) as seen, then forget the oldest ids beyond
    SEEN_KEEP, never one of `listed` (the ids the feed lists now, at most
    SEEN_KEEP): an entry whose date moved up keeps its old place."""
    # insert oldest first so the newest entry gets the highest rowid
    await db.executemany(
        "INSERT OR IGNORE INTO feed_seen (feed_id, entry_id) VALUES (?, ?)",
        [(feed_id, e.id) for e in reversed(new)],
    )
    rows = await db.fetchall(
        "SELECT rowid AS seen_rowid, entry_id FROM feed_seen WHERE feed_id = ? ORDER BY rowid",
        (feed_id,),
    )
    surplus = len(rows) - SEEN_KEEP
    if surplus > 0:
        drop = [r["seen_rowid"] for r in rows if r["entry_id"] not in listed][:surplus]
        await db.executemany("DELETE FROM feed_seen WHERE rowid = ?", [(r,) for r in drop])


async def mark_seen(db: Database, feed_id: int, entries: Sequence[FeedEntry]) -> None:
    """Record `entries` (newest first; only the newest SEEN_KEEP count) as seen
    so polling won't post them."""
    listed = entries[:SEEN_KEEP]
    if listed:
        async with db.transaction():
            await _insert_seen(db, feed_id, listed, {e.id for e in listed})


async def select_new(db: Database, feed_id: int, entries: Sequence[FeedEntry]) -> list[FeedEntry]:
    """Return unseen entries oldest first and mark them seen.

    `entries` is expected newest first (as `parse_feed` returns); only the
    newest SEEN_KEEP count, older ones are ignored. On a feed's first run
    (nothing seen yet) every entry is marked seen but only the newest
    FIRST_RUN_POSTS are returned, so adding a feed doesn't flood the channel.
    """
    listed = entries[:SEEN_KEEP]
    async with db.transaction():
        # read and write in one transaction: two polls of the same feed can't
        # both see an entry as new (and post it twice)
        rows = await db.fetchall("SELECT entry_id FROM feed_seen WHERE feed_id = ?", (feed_id,))
        seen = {r["entry_id"] for r in rows}
        first_run = not seen
        unseen: list[FeedEntry] = []
        for entry in listed:
            if entry.id not in seen:
                seen.add(entry.id)
                unseen.append(entry)
        if not unseen:
            return []
        await _insert_seen(db, feed_id, unseen, {e.id for e in listed})
    if first_run:
        unseen = unseen[:FIRST_RUN_POSTS]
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


async def add_forward(db: Database, message_id: int, original_id: int, channel_id: int) -> None:
    """Record forward `message_id` (in `channel_id`) of #news-feed post `original_id`."""
    await db.execute(
        "INSERT OR REPLACE INTO news_feed_forwards (message_id, original_id, channel_id) "
        "VALUES (?, ?, ?)",
        (message_id, original_id, channel_id),
    )


async def take_forwards(db: Database, message_ids: Iterable[int]) -> list[tuple[int, int]]:
    """(message_id, channel_id) of the forwards of these deleted messages, now
    forgotten (as is any of them that is itself a forward)."""
    ids = list(message_ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    async with db.transaction():
        rows = await db.fetchall(
            f"SELECT message_id, channel_id FROM news_feed_forwards WHERE original_id IN ({marks})",
            ids,
        )
        await db.execute(
            f"DELETE FROM news_feed_forwards WHERE original_id IN ({marks}) "
            f"OR message_id IN ({marks})",
            [*ids, *ids],
        )
    return [(r["message_id"], r["channel_id"]) for r in rows]


async def prune_forwards(db: Database, before_original_id: int) -> None:
    """Forget the forwards of posts older than `before_original_id` (message ids
    grow with time): deleting such a post leaves its forwards up."""
    await db.execute("DELETE FROM news_feed_forwards WHERE original_id < ?", (before_original_id,))
