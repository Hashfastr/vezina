from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import httpx
import pytest
import respx

from tests.conftest import FIXTURES
from vezina.cogs import feeds as cog_mod
from vezina.config import Config
from vezina.feeds.fetch import FeedEntry
from vezina.feeds.store import Feed, add_feed, list_feeds

URL = "https://example.com/feed.xml"
RSS = (FIXTURES / "feeds" / "rss.xml").read_bytes()
NHL_STORIES = (FIXTURES / "feeds" / "nhl_stories.json").read_bytes()
FORGE = "https://forge-dapi.d3.nhle.com/"


def entry(n: int) -> FeedEntry:
    return FeedEntry(
        f"id{n}", f"t{n}", f"https://x/{n}", datetime(2026, 1, n, tzinfo=UTC), "", None
    )


def fake_channel(channel_id: int, name: str = "") -> MagicMock:
    ch = MagicMock()
    ch.id = channel_id
    ch.name = name
    ch.mention = f"<#{channel_id}>"
    ch.send = AsyncMock()
    return ch


@pytest.fixture
def make_cog(db):
    async def make(channels=()):
        by_id = {c.id: c for c in channels}
        bot = SimpleNamespace(config=Config(), db=db, get_channel=by_id.get, guilds=[])
        cog = cog_mod.Feeds(cast(Any, bot))
        cog.http = httpx.AsyncClient()
        guild = SimpleNamespace(text_channels=list(channels))
        return cog, guild

    return make


# --- pure helpers -------------------------------------------------------------


def test_target_channel_name():
    assert cog_mod.target_channel_name(None) == "news-feed"
    assert cog_mod.target_channel_name(cog_mod.resolve_team("tor")) == "maple-leafs-feed"


def test_is_http_url():
    assert cog_mod.is_http_url("https://a.b/feed")
    assert cog_mod.is_http_url("http://a.b")
    assert not cog_mod.is_http_url("ftp://a.b/feed")
    assert not cog_mod.is_http_url("javascript:alert(1)")
    assert not cog_mod.is_http_url("https://")


def test_join_lines_caps_length():
    text = cog_mod.join_lines(["x" * 100] * 50)
    assert len(text) <= cog_mod.MESSAGE_MAX
    assert text.endswith("more")
    assert cog_mod.join_lines(["a", "b"]) == "a\nb"


# --- /feed add ----------------------------------------------------------------


@respx.mock
async def test_add_team_feed(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    cog, guild = await make_cog([fake_channel(5, "maple-leafs-feed")])
    text = await cog.add_feed(guild, URL, "tor")
    assert "added" in text
    (feed,) = await list_feeds(db)
    assert (feed.url, feed.channel_id, feed.team) == (URL, 5, "TOR")


@respx.mock
async def test_add_general_feed(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    cog, guild = await make_cog([fake_channel(6, "news-feed")])
    assert "added" in await cog.add_feed(guild, URL, None)
    (feed,) = await list_feeds(db)
    assert (feed.channel_id, feed.team) == (6, None)


async def test_add_rejects_bad_scheme(make_cog, db):
    cog, guild = await make_cog([fake_channel(6, "news-feed")])
    assert "http" in await cog.add_feed(guild, "ftp://example.com/feed", None)
    assert await list_feeds(db) == []


async def test_add_rejects_unknown_team(make_cog, db):
    cog, guild = await make_cog([fake_channel(6, "news-feed")])
    assert "Unknown team" in await cog.add_feed(guild, URL, "XYZ")


async def test_add_missing_channel(make_cog):
    cog, guild = await make_cog([])
    assert "No #news-feed" in await cog.add_feed(guild, URL, None)


@respx.mock
async def test_add_duplicate(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    cog, guild = await make_cog([fake_channel(6, "news-feed")])
    await cog.add_feed(guild, URL, None)
    assert "already subscribed" in await cog.add_feed(guild, URL, None)
    assert len(await list_feeds(db)) == 1


@respx.mock
async def test_add_rejects_not_a_feed(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"<html><body>hi</body></html>"))
    cog, guild = await make_cog([fake_channel(6, "news-feed")])
    assert "does not look like" in await cog.add_feed(guild, URL, None)
    assert await list_feeds(db) == []


@respx.mock
async def test_add_reports_fetch_error(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(404))
    cog, guild = await make_cog([fake_channel(6, "news-feed")])
    assert "Could not fetch" in await cog.add_feed(guild, URL, None)
    assert await list_feeds(db) == []


async def test_add_command_replies(make_cog):
    cog, guild = await make_cog([])
    interaction = SimpleNamespace(
        guild=guild,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await cog.add.callback(cog, interaction, "ftp://x", None)
    assert "http" in interaction.followup.send.await_args.args[0]


# --- /feed remove, list -------------------------------------------------------


async def test_remove_command(make_cog, db):
    cog, _ = await make_cog()
    fid = await add_feed(db, URL, 1)
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await cog.remove.callback(cog, interaction, fid)
    assert "removed" in interaction.response.send_message.await_args.args[0]
    await cog.remove.callback(cog, interaction, fid)
    assert "No feed" in interaction.response.send_message.await_args.args[0]


async def test_list_text(make_cog, db):
    cog, _ = await make_cog()
    assert await cog.list_text(None) == "No feeds."
    a = await add_feed(db, URL, 1, "TOR")
    await add_feed(db, "https://other/feed", 2)
    text = await cog.list_text(None)
    assert f"`{a}` <#1> [TOR] {URL}" in text and "https://other/feed" in text
    assert "other" not in await cog.list_text("tor")
    assert "Unknown team" in await cog.list_text("XYZ")


# --- polling loop -------------------------------------------------------------


def feed(fid: int, channel_id: int, team: str | None = None) -> Feed:
    return Feed(fid, f"https://f{fid}.example.com/rss", channel_id, team, None, None)


async def test_post_feed_order_and_cap(make_cog):
    ch = fake_channel(1)
    cog, _ = await make_cog([ch])
    new = [entry(n) for n in range(1, 9)]  # oldest first, as poll_feed returns
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=new)):
        sent = await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "EDM"))
    assert sent == cog_mod.MAX_POSTS_PER_FEED
    titles = [c.kwargs["embed"].title for c in ch.send.await_args_list]
    assert titles == ["t4", "t5", "t6", "t7", "t8"]
    assert ch.send.await_args.kwargs["embed"].footer.text == "f1.example.com"


async def test_post_feed_skips_missing_channel(make_cog):
    cog, _ = await make_cog([])
    poll = AsyncMock()
    with patch.object(cog_mod, "poll_feed", poll):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 99)) == 0
    poll.assert_not_awaited()


async def test_loop_isolates_per_feed_errors(make_cog, db):
    channels = [fake_channel(i) for i in (1, 2, 3)]
    cog, _ = await make_cog(channels)
    for i in (1, 2, 3):
        await add_feed(db, f"https://f{i}/rss", i)
    resp: Any = SimpleNamespace(status=500, reason="err")
    poll = AsyncMock(side_effect=[httpx.ConnectError("down"), [entry(1)], [entry(2)]])
    channels[2].send.side_effect = discord.HTTPException(resp, "boom")
    with patch.object(cog_mod, "poll_feed", poll):
        await cog.poll_loop.coro(cog)
    assert poll.await_count == 3
    channels[1].send.assert_awaited_once()
    channels[2].send.assert_awaited_once()


@respx.mock
async def test_loop_end_to_end_first_run_posts_newest(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    ch = fake_channel(1)
    cog, _ = await make_cog([ch])
    await add_feed(db, URL, 1)
    await cog.poll_loop.coro(cog)
    ch.send.assert_awaited_once()
    await cog.poll_loop.coro(cog)
    ch.send.assert_awaited_once()


async def test_cog_load_and_unload(make_cog):
    cog, _ = await make_cog()
    with patch.object(cog.poll_loop, "start") as start:
        await cog.cog_load()
    start.assert_called_once()
    assert cog.poll_loop.minutes == Config().feeds.poll_minutes
    assert cog.http.headers["User-Agent"] == cog_mod.USER_AGENT
    await cog.cog_unload()
    assert cog.http.is_closed


async def test_feed_follows_a_recreated_channel_after_archive(make_cog, db):
    from vezina import names
    from vezina.feeds.store import list_feeds

    archived = fake_channel(1)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    fresh = fake_channel(2)
    fresh.name = names.NEWS_FEED
    fresh.category = SimpleNamespace(name="News")
    cog, guild = await make_cog([archived, fresh])
    cog.bot.guilds = [guild]
    stored = feed(7, 1)
    await db.execute("INSERT INTO feeds (id, url, channel_id) VALUES (7, 'u', 1)")
    assert await cog_mod.feed_channel(cog.bot, stored) is fresh
    assert [f.channel_id for f in await list_feeds(db)] == [2]


async def test_feed_repointed_onto_a_channel_already_subscribed_is_dropped(make_cog, db):
    from vezina import names

    archived = fake_channel(1)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    fresh = fake_channel(2, names.NEWS_FEED)
    fresh.category = SimpleNamespace(name=names.NEWS)
    cog, guild = await make_cog([archived, fresh])
    cog.bot.guilds = [guild]
    await db.execute("INSERT INTO feeds (id, url, channel_id) VALUES (7, 'u', 1)")
    await db.execute("INSERT INTO feeds (id, url, channel_id) VALUES (8, 'u', 2)")
    assert await cog_mod.feed_channel(cog.bot, feed(7, 1)) is None
    assert [(f.id, f.channel_id) for f in await list_feeds(db)] == [(8, 2)]


@respx.mock
async def test_add_prefers_the_live_channel_over_an_archived_copy(make_cog, db):
    from vezina import names

    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    archived = fake_channel(1, "maple-leafs-feed")
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    stray = fake_channel(2, "maple-leafs-feed")
    stray.category = SimpleNamespace(name=names.GENERAL)
    live = fake_channel(3, "maple-leafs-feed")
    live.category = SimpleNamespace(name="Toronto Maple Leafs")
    cog, guild = await make_cog([archived, stray, live])
    assert "added" in await cog.add_feed(guild, URL, "tor")
    assert [f.channel_id for f in await list_feeds(db)] == [3]


async def test_add_ignores_an_archived_only_channel(make_cog):
    from vezina import names

    archived = fake_channel(1, names.NEWS_FEED)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    cog, guild = await make_cog([archived])
    assert "No #news-feed" in await cog.add_feed(guild, URL, None)


# --- NHL.com news -------------------------------------------------------------


@respx.mock
async def test_add_nhl_stories_feed(make_cog, db):
    respx.get(url__startswith=FORGE).mock(return_value=httpx.Response(200, content=NHL_STORIES))
    cog, guild = await make_cog([fake_channel(5, "canadiens-feed")])
    url = cog_mod.nhl_news_url(cog_mod.teams.team("MTL"))
    assert "added" in await cog.add_feed(guild, url, "MTL")


@respx.mock
async def test_add_rejects_bad_nhl_stories(make_cog, db):
    respx.get(url__startswith=FORGE).mock(return_value=httpx.Response(200, content=b"{}"))
    cog, guild = await make_cog([fake_channel(5, "canadiens-feed")])
    url = cog_mod.nhl_news_url(cog_mod.teams.team("MTL"))
    assert "NHL.com" in await cog.add_feed(guild, url, "MTL")
    assert await list_feeds(db) == []


async def test_nhl_news_step_subscribes_each_team_feed_channel(db):
    channels = [
        fake_channel(i, cog_mod.target_channel_name(t))
        for i, t in enumerate(cog_mod.teams.TEAMS, start=1)
        if t.abbrev != "TOR"
    ]
    bot = SimpleNamespace(db=db)
    guild = SimpleNamespace(text_channels=channels)
    text = await cog_mod.nhl_news_step(bot, cast(Any, guild))
    assert text == "NHL.com news feeds: 31 added. No feed channel for TOR."
    feeds = await list_feeds(db)
    by_team = {f.team: f for f in feeds}
    assert len(feeds) == 31 and "TOR" not in by_team
    mtl = by_team["MTL"]
    assert mtl.url == cog_mod.nhl_news_url(cog_mod.teams.team("MTL"))
    assert next(c for c in channels if c.id == mtl.channel_id).name == "canadiens-feed"
    # rerunning /setup adds nothing
    again = await cog_mod.nhl_news_step(bot, cast(Any, guild))
    assert again is not None and again.startswith("NHL.com news feeds: 0 added.")
    assert len(await list_feeds(db)) == 31


def test_feeds_cog_declares_setup_step():
    assert (45, cog_mod.nhl_news_step) in cog_mod.Feeds.setup_steps
