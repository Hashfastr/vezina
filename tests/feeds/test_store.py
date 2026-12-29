import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from tests.data import FIXTURES
from vezina.feeds.fetch import FeedEntry, nhl_news_url
from vezina.feeds.store import (
    TITLE_WINDOW,
    add_feed,
    add_forward,
    list_feeds,
    mark_seen,
    poll_feed,
    prune_forwards,
    recent_titles,
    record_title,
    remove_feed,
    select_new,
    set_channel,
    take_forwards,
    update_cache,
)
from vezina.nhl.teams import team

URL = "https://example.com/feed.xml"
RSS = (FIXTURES / "feeds" / "rss.xml").read_bytes()
NHL_STORIES = (FIXTURES / "feeds" / "nhl_stories.json").read_bytes()


def entry(n: int) -> FeedEntry:
    return FeedEntry(f"id{n}", f"t{n}", f"https://x/{n}", None, "", None)


def newest_first(*ns: int) -> list[FeedEntry]:
    return [entry(n) for n in sorted(ns, reverse=True)]


async def test_add_and_list(db):
    a = await add_feed(db, URL, 1, team="TOR")
    b = await add_feed(db, "https://other/feed", 2)
    feeds = await list_feeds(db)
    assert [f.id for f in feeds] == [a, b]
    assert feeds[0].team == "TOR" and feeds[0].channel_id == 1
    assert feeds[1].team is None and feeds[1].etag is None


async def test_add_duplicate_raises(db):
    await add_feed(db, URL, 1)
    with pytest.raises(sqlite3.IntegrityError):
        await add_feed(db, URL, 1)
    await add_feed(db, URL, 2)  # same URL, other channel is fine


async def test_remove_feed_cascades_seen(db):
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, newest_first(1))
    assert await remove_feed(db, fid) is True
    assert await remove_feed(db, fid) is False
    assert await list_feeds(db) == []
    assert await db.fetchall("SELECT * FROM feed_seen") == []


async def test_update_cache(db):
    fid = await add_feed(db, URL, 1)
    await update_cache(db, fid, '"e"', "lm")
    (feed,) = await list_feeds(db)
    assert (feed.etag, feed.last_modified) == ('"e"', "lm")


async def test_select_new_first_run_returns_only_newest(db):
    fid = await add_feed(db, URL, 1)
    assert await select_new(db, fid, newest_first(1, 2, 3)) == [entry(3)]
    assert await select_new(db, fid, newest_first(1, 2, 3)) == []


async def test_select_new_returns_unseen_oldest_first(db):
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, newest_first(1))
    assert await select_new(db, fid, newest_first(1, 2, 3)) == [entry(2), entry(3)]
    assert await select_new(db, fid, newest_first(2, 3, 4)) == [entry(4)]


async def test_select_new_collapses_duplicate_ids(db):
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, newest_first(1))
    assert await select_new(db, fid, [entry(2), entry(2)]) == [entry(2)]


async def test_select_new_empty_first_run_stays_first_run(db):
    fid = await add_feed(db, URL, 1)
    assert await select_new(db, fid, []) == []
    assert await select_new(db, fid, newest_first(1, 2)) == [entry(2)]


async def test_select_new_is_per_feed(db):
    a = await add_feed(db, URL, 1)
    b = await add_feed(db, URL, 2)
    await select_new(db, a, newest_first(1, 2))
    assert await select_new(db, b, newest_first(1, 2)) == [entry(2)]


@respx.mock
async def test_poll_feed_end_to_end(db):
    route = respx.get(URL)
    route.side_effect = [
        httpx.Response(200, content=RSS, headers={"ETag": '"v1"'}),
        httpx.Response(304),
    ]
    await add_feed(db, URL, 1)
    async with httpx.AsyncClient() as http:
        (feed,) = await list_feeds(db)
        first = await poll_feed(db, http, feed)
        assert [e.id for e in first] == ["guid-newest"]

        (feed,) = await list_feeds(db)
        assert feed.etag == '"v1"'
        assert await poll_feed(db, http, feed) == []
    assert route.calls.last.request.headers["If-None-Match"] == '"v1"'
    seen = await db.fetchall("SELECT entry_id FROM feed_seen")
    assert len(seen) == 4


@respx.mock
async def test_poll_feed_posts_new_entries_after_first_run(db):
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, [entry(0)])  # feed already initialised
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    async with httpx.AsyncClient() as http:
        (feed,) = await list_feeds(db)
        got = await poll_feed(db, http, feed)
    assert [e.title for e in got] == [
        "Only a title",
        "Older story",
        "No guid story",
        "Newest story",
    ]


async def test_seen_ids_are_capped_per_feed(db, monkeypatch):
    from datetime import datetime

    from vezina.feeds import store as feed_store
    from vezina.feeds.fetch import FeedEntry

    monkeypatch.setattr(feed_store, "SEEN_KEEP", 3)
    fid = await feed_store.add_feed(db, "https://x/rss", 1)

    def entries(*ids):
        return [FeedEntry(i, i, "https://x/" + i, datetime(2026, 1, 1), "", None) for i in ids]

    await feed_store.select_new(db, fid, entries("a", "b"))
    await feed_store.select_new(db, fid, entries("e", "d", "c", "b", "a"))
    rows = await db.fetchall("SELECT entry_id FROM feed_seen WHERE feed_id = ?", (fid,))
    assert sorted(r["entry_id"] for r in rows) == ["c", "d", "e"]


async def test_concurrent_select_new_returns_each_entry_once(db):
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, newest_first(1))
    got = await asyncio.gather(*(select_new(db, fid, newest_first(1, 2)) for _ in range(2)))
    assert sorted(got, key=len) == [[], [entry(2)]]


async def test_cap_drops_the_oldest_entry_of_a_batch_first(db, monkeypatch):
    from vezina.feeds import store as feed_store

    monkeypatch.setattr(feed_store, "SEEN_KEEP", 2)
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, newest_first(1, 2, 3))  # one batch, over the cap
    rows = await db.fetchall("SELECT entry_id FROM feed_seen WHERE feed_id = ?", (fid,))
    assert sorted(r["entry_id"] for r in rows) == ["id2", "id3"]


async def test_a_feed_longer_than_the_cap_posts_nothing_old_on_later_polls(db, monkeypatch):
    """A feed listing more than SEEN_KEEP entries: every poll after the first
    finds only the entries that are really new, never ones it already saw."""
    from vezina.feeds import store as feed_store

    monkeypatch.setattr(feed_store, "SEEN_KEEP", 10)
    fid = await add_feed(db, URL, 1)
    listing = newest_first(*range(15))
    assert await select_new(db, fid, listing) == [entry(14)]  # first run: newest only
    for _ in range(4):  # the same listing, poll after poll
        assert await select_new(db, fid, listing) == []
    listing = newest_first(*range(1, 17))  # two new entries, the oldest one dropped
    assert await select_new(db, fid, listing) == [entry(15), entry(16)]
    for _ in range(4):
        assert await select_new(db, fid, listing) == []


async def test_mark_seen_keeps_the_newest_entries_of_a_long_listing(db, monkeypatch):
    from vezina.feeds import store as feed_store

    monkeypatch.setattr(feed_store, "SEEN_KEEP", 10)
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, [entry(0)])  # first run done
    listing = newest_first(*range(30))  # a backfill reads more than the cap
    await mark_seen(db, fid, listing)
    rows = await db.fetchall("SELECT entry_id FROM feed_seen WHERE feed_id = ?", (fid,))
    assert sorted(r["entry_id"] for r in rows) == sorted(f"id{n}" for n in range(20, 30))
    for _ in range(3):
        assert await select_new(db, fid, listing) == []


async def test_cap_never_forgets_an_entry_the_feed_still_lists(db, monkeypatch):
    """An entry whose date moved up keeps its old (low) place among the seen
    ids: the trim must skip it while the feed lists it, else it is posted again."""
    from vezina.feeds import store as feed_store

    monkeypatch.setattr(feed_store, "SEEN_KEEP", 3)
    fid = await add_feed(db, URL, 1)
    await select_new(db, fid, [entry(2), entry(1)])
    assert await select_new(db, fid, [entry(1), entry(3), entry(2)]) == [entry(3)]
    assert await select_new(db, fid, [entry(4), entry(1), entry(3)]) == [entry(4)]
    assert await select_new(db, fid, [entry(5), entry(4), entry(1)]) == [entry(5)]
    assert await select_new(db, fid, [entry(5), entry(4), entry(1)]) == []


async def test_set_channel_moves_a_feed(db):
    fid = await add_feed(db, URL, 1)
    assert await set_channel(db, fid, 2) is True
    assert [f.channel_id for f in await list_feeds(db)] == [2]


async def test_set_channel_onto_an_existing_subscription_drops_the_duplicate(db):
    stale = await add_feed(db, URL, 1)
    live = await add_feed(db, URL, 2)
    await add_feed(db, "https://other/rss", 2)
    assert await set_channel(db, stale, 2) is False
    assert sorted(f.id for f in await list_feeds(db) if f.url == URL) == [live]
    assert len(await list_feeds(db)) == 2


async def test_mark_seen_keeps_polling_from_posting(db):
    feed_id = await add_feed(db, URL, 1)
    await select_new(db, feed_id, [entry(1)])  # first run done
    await mark_seen(db, feed_id, [entry(3), entry(2)])
    assert await select_new(db, feed_id, [entry(4), entry(3), entry(2)]) == [entry(4)]


@respx.mock
async def test_poll_feed_asks_nhl_for_a_short_page(db):
    url = nhl_news_url(team("MTL"))
    route = respx.get(url__startswith="https://forge-dapi.d3.nhle.com/").mock(
        return_value=httpx.Response(200, content=NHL_STORIES)
    )
    await add_feed(db, url, 1)
    async with httpx.AsyncClient() as http:
        (feed,) = await list_feeds(db)
        assert len(await poll_feed(db, http, feed)) == 1  # first run: newest only
    assert route.calls.last.request.url.params["$limit"] == "10"
    assert (await list_feeds(db))[0].url == url  # the stored URL is unchanged


async def test_recent_titles_remember_a_channel_for_the_window(db):
    now = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
    await record_title(db, 1, "recap", now)
    assert await recent_titles(db, 1, now + TITLE_WINDOW - timedelta(minutes=1)) == {"recap"}
    assert await recent_titles(db, 2, now) == set()  # per channel
    assert await recent_titles(db, 1, now + TITLE_WINDOW + timedelta(minutes=1)) == set()


async def test_record_title_refreshes_and_prunes(db):
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    await record_title(db, 1, "old", t0)
    later = t0 + TITLE_WINDOW + timedelta(hours=1)
    await record_title(db, 1, "new", later)
    rows = await db.fetchall("SELECT title_key FROM feed_posted")
    assert [r["title_key"] for r in rows] == ["new"]  # the expired row is gone
    await record_title(db, 1, "new", later + timedelta(hours=1))
    assert await recent_titles(db, 1, later + TITLE_WINDOW + timedelta(minutes=30)) == {"new"}


# --- #news-feed forwards (deleted with their post) ------------------------------


async def test_take_forwards_returns_a_posts_forwards_once(db):
    await add_forward(db, 901, 77, 1)
    await add_forward(db, 902, 77, 2)
    await add_forward(db, 903, 78, 3)
    assert sorted(await take_forwards(db, [77])) == [(901, 1), (902, 2)]
    assert await take_forwards(db, [77]) == []  # forgotten
    assert await take_forwards(db, [78, 79]) == [(903, 3)]
    assert await take_forwards(db, []) == []


async def test_a_forward_deleted_by_hand_is_forgotten(db):
    await add_forward(db, 901, 77, 1)
    assert await take_forwards(db, [901]) == []  # the forward itself went
    assert await take_forwards(db, [77]) == []


async def test_prune_forwards_forgets_older_posts_only(db):
    await add_forward(db, 901, 77, 1)
    await add_forward(db, 902, 200, 2)
    await prune_forwards(db, 100)
    assert await take_forwards(db, [77, 200]) == [(902, 2)]
