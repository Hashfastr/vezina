import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import httpx
import pytest
import respx

from tests.data import FIXTURES
from tests.fakes import (
    fake_category,
    fake_channel,
    fake_guild,
    fake_interaction,
    fake_role,
    http_error,
    not_found,
)
from vezina import names
from vezina.cogs import feeds as cog_mod
from vezina.config import Config
from vezina.feeds import safe_http
from vezina.feeds.fetch import FeedEntry, Window
from vezina.feeds.store import TITLE_WINDOW, Feed, add_feed, list_feeds, select_new
from vezina.services.quiet_deletes import QuietDeletes
from vezina.services.text import MESSAGE_MAX

URL = "https://example.com/feed.xml"
RSS = (FIXTURES / "feeds" / "rss.xml").read_bytes()
NHL_STORIES = (FIXTURES / "feeds" / "nhl_stories.json").read_bytes()
FORGE = "https://forge-dapi.d3.nhle.com/"


def entry(n: int) -> FeedEntry:
    return FeedEntry(
        f"id{n}", f"t{n}", f"https://x/{n}", datetime(2026, 1, n, tzinfo=UTC), "", None
    )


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
    assert cog_mod.target_channel_name(None) == "news"
    assert cog_mod.target_channel_name(cog_mod.resolve_team("tor")) == "maple-leafs-feed"


def test_is_http_url():
    assert cog_mod.is_http_url("https://a.b/feed")
    assert cog_mod.is_http_url("http://a.b")
    assert not cog_mod.is_http_url("ftp://a.b/feed")
    assert not cog_mod.is_http_url("javascript:alert(1)")
    assert not cog_mod.is_http_url("https://")


async def test_list_text_fits_one_message(make_cog, db):
    cog, _ = await make_cog()
    for i in range(60):
        await add_feed(db, f"https://example.com/{'x' * 60}/{i}", 1)
    text = await cog.list_text(None)
    assert len(text) <= MESSAGE_MAX and text.endswith("more")


# --- /feed add ----------------------------------------------------------------


@respx.mock
async def test_add_team_feed(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    cog, guild = await make_cog([fake_channel("maple-leafs-feed", channel_id=5)])
    text = await cog.add_feed(guild, URL, "tor")
    assert "added" in text
    (feed,) = await list_feeds(db)
    assert (feed.url, feed.channel_id, feed.team) == (URL, 5, "TOR")


@respx.mock
async def test_add_general_feed(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    cog, guild = await make_cog([fake_channel("news", channel_id=6)])
    assert "added" in await cog.add_feed(guild, URL, None)
    (feed,) = await list_feeds(db)
    assert (feed.channel_id, feed.team) == (6, None)


async def test_add_rejects_bad_scheme(make_cog, db):
    cog, guild = await make_cog([fake_channel("news", channel_id=6)])
    assert "http" in await cog.add_feed(guild, "ftp://example.com/feed", None)
    assert await list_feeds(db) == []


async def test_add_rejects_unknown_team(make_cog, db):
    cog, guild = await make_cog([fake_channel("news", channel_id=6)])
    assert "Unknown team" in await cog.add_feed(guild, URL, "XYZ")


async def test_add_missing_channel(make_cog):
    cog, guild = await make_cog([])
    assert "No #news" in await cog.add_feed(guild, URL, None)


@respx.mock
async def test_add_duplicate(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    cog, guild = await make_cog([fake_channel("news", channel_id=6)])
    await cog.add_feed(guild, URL, None)
    assert "already subscribed" in await cog.add_feed(guild, URL, None)
    assert len(await list_feeds(db)) == 1


@respx.mock
async def test_add_rejects_not_a_feed(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"<html><body>hi</body></html>"))
    cog, guild = await make_cog([fake_channel("news", channel_id=6)])
    assert "does not look like an RSS or Atom feed" in await cog.add_feed(guild, URL, None)
    assert await list_feeds(db) == []


@respx.mock
async def test_add_reports_fetch_error(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(404))
    cog, guild = await make_cog([fake_channel("news", channel_id=6)])
    assert "Could not fetch" in await cog.add_feed(guild, URL, None)
    assert await list_feeds(db) == []


async def test_add_command_replies(make_cog):
    cog, guild = await make_cog([])
    interaction = fake_interaction(guild=guild)
    await cog.add.callback(cog, interaction, "ftp://x", None)
    assert "http" in interaction.followup.send.await_args.args[0]


# --- /feed remove, list -------------------------------------------------------


async def test_remove_command(make_cog, db):
    cog, _ = await make_cog()
    fid = await add_feed(db, URL, 1)
    interaction = fake_interaction()
    await cog.remove.callback(cog, interaction, fid)
    assert "removed" in interaction.response.send_message.await_args.args[0]
    interaction = fake_interaction()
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
    ch = fake_channel(channel_id=1)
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


async def test_post_feed_skips_an_entry_discord_refuses_and_posts_the_rest(make_cog):
    """Polling already marked the entries seen: one refused send (an over-long
    link, a 5xx) must not drop the entries after it."""
    ch = fake_channel(channel_id=1)
    refused = discord.HTTPException(MagicMock(status=400), "Invalid Form Body")
    ch.send.side_effect = [refused, MagicMock(), MagicMock()]
    cog, _ = await make_cog([ch])
    new = [entry(1), entry(2), entry(3)]
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=new)):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "EDM")) == 2
    titles = [c.kwargs["embed"].title for c in ch.send.await_args_list]
    assert titles == ["t1", "t2", "t3"]


async def test_a_feed_of_a_retired_team_is_skipped_with_a_warning(make_cog, db, caplog):
    ch = fake_channel(channel_id=1)
    cog, _ = await make_cog([ch])
    await add_feed(db, URL, 1, "ARI")  # no longer an NHL team
    poll = AsyncMock(return_value=[entry(1)])
    with (
        patch.object(cog_mod, "poll_feed", poll),
        caplog.at_level(logging.WARNING, logger=cog_mod.log.name),
    ):
        assert await cog.poll_all() == (1, 0)  # skipped, not a failure
    poll.assert_not_awaited()
    ch.send.assert_not_awaited()
    [record] = [r for r in caplog.records if r.name == cog_mod.log.name]
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert "'ARI'" in record.getMessage()


async def test_a_feed_with_nothing_new_is_not_a_failure(make_cog, db):
    cog, _ = await make_cog([fake_channel(channel_id=1)])
    await add_feed(db, URL, 1)
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[])):
        assert await cog.poll_all() == (1, 0)


async def test_loop_isolates_per_feed_errors(make_cog, db):
    channels = [fake_channel(channel_id=i) for i in (1, 2, 3)]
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


async def test_a_feed_timing_out_is_a_warning_not_a_traceback(make_cog, db, caplog):
    cog, _ = await make_cog([fake_channel(channel_id=1)])
    await add_feed(db, URL, 1)
    with (
        patch.object(cog_mod, "poll_feed", AsyncMock(side_effect=TimeoutError())),
        caplog.at_level(logging.WARNING, logger=cog_mod.log.name),
    ):
        assert await cog.poll_all() == (1, 1)
    [record] = [r for r in caplog.records if r.name == cog_mod.log.name]
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert "TimeoutError" in record.getMessage()


@respx.mock
async def test_loop_end_to_end_first_run_posts_newest(make_cog, db):
    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    ch = fake_channel(channel_id=1)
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
    from vezina.feeds.store import list_feeds

    archived = fake_channel(channel_id=1)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    fresh = fake_channel(channel_id=2)
    fresh.name = names.NEWS
    fresh.category = SimpleNamespace(name=names.INFORMATION)
    cog, guild = await make_cog([archived, fresh])
    cog.bot.guilds = [guild]
    stored = feed(7, 1)
    await db.execute("INSERT INTO feeds (id, url, channel_id) VALUES (7, 'u', 1)")
    assert await cog_mod.feed_channel(cog.bot, stored, None) is fresh
    assert [f.channel_id for f in await list_feeds(db)] == [2]


async def test_feed_repointed_onto_a_channel_already_subscribed_is_dropped(make_cog, db):

    archived = fake_channel(channel_id=1)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    fresh = fake_channel(names.NEWS, channel_id=2)
    fresh.category = SimpleNamespace(name=names.INFORMATION)
    cog, guild = await make_cog([archived, fresh])
    cog.bot.guilds = [guild]
    await db.execute("INSERT INTO feeds (id, url, channel_id) VALUES (7, 'u', 1)")
    await db.execute("INSERT INTO feeds (id, url, channel_id) VALUES (8, 'u', 2)")
    assert await cog_mod.feed_channel(cog.bot, feed(7, 1), None) is None
    assert [(f.id, f.channel_id) for f in await list_feeds(db)] == [(8, 2)]


@respx.mock
async def test_add_prefers_the_live_channel_over_an_archived_copy(make_cog, db):

    respx.get(URL).mock(return_value=httpx.Response(200, content=RSS))
    archived = fake_channel("maple-leafs-feed", channel_id=1)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    stray = fake_channel("maple-leafs-feed", channel_id=2)
    stray.category = SimpleNamespace(name=names.GENERAL)
    live = fake_channel("maple-leafs-feed", channel_id=3)
    live.category = SimpleNamespace(name="Toronto Maple Leafs")
    cog, guild = await make_cog([archived, stray, live])
    assert "added" in await cog.add_feed(guild, URL, "tor")
    assert [f.channel_id for f in await list_feeds(db)] == [3]


async def test_add_ignores_an_archived_only_channel(make_cog):

    archived = fake_channel(names.NEWS, channel_id=1)
    archived.category = SimpleNamespace(name=names.ARCHIVE)
    cog, guild = await make_cog([archived])
    assert "No #news" in await cog.add_feed(guild, URL, None)


@respx.mock  # never fetches: there is no channel to post to
async def test_a_legacy_namesake_is_not_a_feed_channel(make_cog):
    """An earlier /cutover parked the server's old channels in Legacy: an old
    #news there is no more live than an archived one."""
    old = fake_channel("news", SimpleNamespace(name="Legacy 2"), channel_id=1)
    cog, guild = await make_cog([old])
    assert "No #news" in await cog.add_feed(guild, URL, None)
    assert await cog_mod.feed_channel(cog.bot, feed(7, 1), None) is None


# --- NHL.com news -------------------------------------------------------------


@respx.mock
async def test_add_nhl_stories_feed(make_cog, db):
    respx.get(url__startswith=FORGE).mock(return_value=httpx.Response(200, content=NHL_STORIES))
    cog, guild = await make_cog([fake_channel("canadiens-feed", channel_id=5)])
    url = cog_mod.nhl_news_url(cog_mod.teams.team("MTL"))
    assert "added" in await cog.add_feed(guild, url, "MTL")


@respx.mock
async def test_add_rejects_bad_nhl_stories(make_cog, db):
    respx.get(url__startswith=FORGE).mock(return_value=httpx.Response(200, content=b"{}"))
    cog, guild = await make_cog([fake_channel("canadiens-feed", channel_id=5)])
    url = cog_mod.nhl_news_url(cog_mod.teams.team("MTL"))
    assert "does not look like an NHL.com stories feed" in await cog.add_feed(guild, url, "MTL")
    assert await list_feeds(db) == []


async def test_nhl_news_step_subscribes_each_team_feed_channel(db):
    channels = [
        fake_channel(cog_mod.target_channel_name(t), channel_id=i)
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
    # rerunning /setup adds nothing, but still reports the missing channel
    again = await cog_mod.nhl_news_step(bot, cast(Any, guild))
    assert again == "NHL.com news feeds: 0 added. No feed channel for TOR."
    assert len(await list_feeds(db)) == 31


async def test_nhl_news_step_is_quiet_when_nothing_changes(db):
    channels = [
        fake_channel(cog_mod.target_channel_name(t), channel_id=i)
        for i, t in enumerate(cog_mod.teams.TEAMS, start=1)
    ]
    bot = SimpleNamespace(db=db)
    guild = SimpleNamespace(text_channels=channels)
    assert await cog_mod.nhl_news_step(bot, cast(Any, guild)) == "NHL.com news feeds: 32 added."
    assert await cog_mod.nhl_news_step(bot, cast(Any, guild)) is None


def test_feeds_cog_declares_setup_step():
    assert (45, cog_mod.nhl_news_step) in cog_mod.Feeds.setup_steps


# --- backfill -------------------------------------------------------------------

BOT_ID = 900


def dated(n: int, days_ago: float) -> FeedEntry:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    return FeedEntry(f"id{n}", f"t{n}", f"https://x/{n}", at, "", None)


def history_channel(channel_id: int, name: str, posts=()) -> MagicMock:
    """A channel whose history holds `posts`: (author id, embed url) pairs."""
    ch = fake_channel(name, channel_id=channel_id)
    ch.history_calls = 0

    def history(limit, after):
        ch.history_calls += 1

        async def gen():
            for author, url in posts:
                yield SimpleNamespace(
                    author=SimpleNamespace(id=author), embeds=[discord.Embed(url=url, title="x")]
                )

        return gen()

    ch.history = history
    return ch


@pytest.fixture
def backfill_env(make_cog, db, monkeypatch):
    async def make(channels, entries, older=()):
        """`entries`: what is in the window; `older`: also read, but older."""
        cog, _ = await make_cog(channels)
        cog.bot.user = SimpleNamespace(id=BOT_ID)
        fetched = AsyncMock(return_value=Window(list(entries), [*entries, *older]))
        monkeypatch.setattr(cog_mod, "fetch_since", fetched)
        return cog, fetched

    return make


async def test_backfill_posts_what_the_channel_misses_oldest_first(backfill_env, db):
    # x/2 is already posted by the bot; x/3 only by someone else
    ch = history_channel(5, "maple-leafs-feed", [(BOT_ID, "https://x/2"), (1, "https://x/3")])
    cog, fetched = await backfill_env([ch], [dated(3, 0.5), dated(2, 1), dated(1, 2)])
    feed_id = await add_feed(db, URL, 5, "TOR")
    assert await cog.backfill(3) == (2, 1, 0)
    posted = [c.kwargs["embed"].url for c in ch.send.await_args_list]
    assert posted == ["https://x/1", "https://x/3"]
    since = fetched.await_args.args[2]
    assert timedelta(days=3) - (datetime.now(UTC) - since) < timedelta(minutes=1)
    # all of them are seen now: polling won't post them again
    assert await select_new(db, feed_id, [dated(3, 0.5), dated(2, 1), dated(1, 2)]) == []


async def test_backfill_before_the_first_poll_marks_older_entries_seen(backfill_env, db):
    ch = history_channel(5, "maple-leafs-feed")
    older = [dated(n, 10 + n) for n in range(10, 20)]
    cog, _ = await backfill_env([ch], [dated(1, 0.5)], older)
    feed_id = await add_feed(db, URL, 5, "TOR")
    assert await cog.backfill(3) == (1, 1, 0)
    # the first poll then finds nothing new: the older entries aren't posted
    assert await select_new(db, feed_id, [dated(1, 0.5), *older]) == []


async def test_backfill_caps_each_feed_and_checks_history_once_per_channel(
    backfill_env, db, monkeypatch
):
    monkeypatch.setattr(cog_mod, "BACKFILL_MAX_PER_FEED", 2)
    ch = history_channel(5, "news")
    cog, _ = await backfill_env([ch], [dated(3, 0.1), dated(2, 0.2), dated(1, 0.3)])
    await add_feed(db, URL, 5)
    await add_feed(db, URL + "?b", 5)
    sent, feeds, failed = await cog.backfill(1)
    # the first feed posts its newest two; the second, same entries, only the one left
    assert (sent, feeds, failed) == (3, 2, 0)
    urls = [c.kwargs["embed"].url for c in ch.send.await_args_list]
    assert urls == ["https://x/2", "https://x/3", "https://x/1"]
    assert ch.history_calls == 1


async def test_backfill_filters_by_team_and_survives_a_failing_feed(backfill_env, db):
    tor, edm = history_channel(5, "maple-leafs-feed"), history_channel(6, "oilers-feed")
    cog, fetched = await backfill_env([tor, edm], [dated(1, 0.1)])
    await add_feed(db, URL, 5, "TOR")
    await add_feed(db, URL + "?edm", 6, "EDM")
    assert await cog.backfill(2, "EDM") == (1, 1, 0)
    tor.send.assert_not_awaited()
    fetched.side_effect = httpx.ConnectError("down")
    assert await cog.backfill(2) == (0, 2, 2)


async def test_backfill_skips_a_feed_of_a_retired_team(backfill_env, db):
    ch = history_channel(5, "coyotes-feed")
    cog, fetched = await backfill_env([ch], [dated(1, 0.1)])
    await add_feed(db, URL, 5, "ARI")
    assert await cog.backfill(2) == (0, 1, 0)
    fetched.assert_not_awaited()
    ch.send.assert_not_awaited()


async def test_backfill_text(backfill_env, db):
    cog, _ = await backfill_env([history_channel(5, "maple-leafs-feed")], [dated(1, 0.1)])
    await add_feed(db, URL, 5, "TOR")
    assert await cog.backfill_text(3, "tor") == "Backfilled 3d: 1 posts from 1 feeds."
    assert "Unknown team" in await cog.backfill_text(3, "XXX")


def backfill_interaction(followup_error=None):
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    interaction = fake_interaction(channel=channel)
    interaction.followup.send.side_effect = followup_error
    return interaction


async def test_backfill_command_replies_ephemerally(backfill_env, db):
    cog, _ = await backfill_env([history_channel(5, "maple-leafs-feed")], [dated(1, 0.1)])
    interaction = backfill_interaction()
    await cog.backfill_cmd.callback(cog, cast(Any, interaction), 3, None)
    interaction.followup.send.assert_awaited_once_with(
        "Backfilled 3d: 0 posts from 0 feeds.", ephemeral=True
    )
    interaction.channel.send.assert_not_awaited()


async def test_backfill_command_falls_back_to_the_channel_when_the_token_expired(backfill_env, db):
    cog, _ = await backfill_env([history_channel(5, "maple-leafs-feed")], [dated(1, 0.1)])
    expired = discord.NotFound(MagicMock(status=404), "Unknown Webhook")
    interaction = backfill_interaction(expired)
    await cog.backfill_cmd.callback(cog, cast(Any, interaction), 3, None)
    interaction.channel.send.assert_awaited_once()
    call = interaction.channel.send.await_args
    assert call.args == ("Backfilled 3d: 0 posts from 0 feeds.",)
    mentions = call.kwargs["allowed_mentions"]
    assert not (mentions.everyone or mentions.users or mentions.roles)


async def test_poll_and_backfill_share_connections(make_cog, monkeypatch):
    cog, _ = await make_cog([])
    shared = []

    async def no_feeds(db):
        shared.append(safe_http._shared.get())
        return []

    monkeypatch.setattr(cog_mod, "list_feeds", no_feeds)
    await cog.poll_all()
    await cog.backfill(1)
    assert all(pool is not None for pool in shared) and len(shared) == 2


def test_team_fields_autocomplete():
    for command in (cog_mod.Feeds.add, cog_mod.Feeds.backfill_cmd, cog_mod.Feeds.list_cmd):
        team = next(p for p in command.parameters if p.name == "team")
        assert team.autocomplete


def test_feed_choices_label_and_search():
    nhl = Feed(1, cog_mod.nhl_news_url(cog_mod.teams.team("TOR")), 5, "TOR", None, None)
    rss = Feed(2, "https://example.com/" + "a" * 120, 6, None, None, None)
    assert cog_mod.feed_label(nhl) == "1 · Toronto Maple Leafs · NHL.com news"
    assert len(cog_mod.feed_label(rss)) == 100 and cog_mod.feed_label(rss).endswith("…")
    assert cog_mod.feed_choices([nhl, rss], "") == [
        (cog_mod.feed_label(nhl), 1),
        (cog_mod.feed_label(rss), 2),
    ]
    assert [fid for _, fid in cog_mod.feed_choices([nhl, rss], "leafs nhl")] == [1]
    assert [fid for _, fid in cog_mod.feed_choices([nhl, rss], "example")] == [2]
    assert [fid for _, fid in cog_mod.feed_choices([nhl, rss], "tor")] == [1]


async def test_remove_autocomplete(make_cog, db):
    cog, _ = await make_cog()
    await add_feed(db, URL, 5, "TOR")
    found = await cog.remove_autocomplete(cast(Any, None), "leafs")
    assert [(c.name, c.value) for c in found] == [
        ("1 · Toronto Maple Leafs · example.com/feed.xml", 1)
    ]


# --- the same story twice under different ids (NHL.com team + league recap) ---------

RECAP = "Nelson has hat trick, Avalanche stay hot against Sharks"


def copy(eid: str, link: str, title: str = RECAP) -> FeedEntry:
    return FeedEntry(eid, title, link, datetime(2026, 11, 29, 5, 14, tzinfo=UTC), "", None)


TEAM_COPY = copy("6db15388", "https://www.nhl.com/sharks/news/recap-november-28-2026-x6114")
LEAGUE_COPY = copy("054776b3", "https://www.nhl.com/news/recap-november-28-2026")


async def test_a_story_published_twice_is_posted_once_across_polls(make_cog):
    ch = fake_channel(channel_id=1)
    cog, _ = await make_cog([ch])
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[TEAM_COPY])):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "COL")) == 1
    # 1h16m later the league copy arrives with its own id and link
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[LEAGUE_COPY])):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "COL")) == 0
    assert [c.kwargs["embed"].url for c in ch.send.await_args_list] == [TEAM_COPY.link]


async def test_both_copies_in_one_poll_post_once(make_cog):
    ch = fake_channel(channel_id=1)
    cog, _ = await make_cog([ch])
    # curly quotes, case and spacing don't make a different headline
    league = copy(
        "b",
        "https://www.nhl.com/news/b",
        "  NELSON has hat trick,  Avalanche stay hot against Sharks.",
    )
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[TEAM_COPY, league])):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "COL")) == 1


async def test_another_feed_into_the_same_channel_does_not_repost_the_headline(make_cog):
    ch = fake_channel(channel_id=1)
    cog, _ = await make_cog([ch])
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[TEAM_COPY])):
        await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "COL"))
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[LEAGUE_COPY])):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(2, 1)) == 0


async def test_each_channel_gets_its_own_copy(make_cog):
    col, sjs = fake_channel(channel_id=1), fake_channel(channel_id=2)
    cog, _ = await make_cog([col, sjs])
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[TEAM_COPY])):
        await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "COL"))
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(2, 2, "SJS")) == 1
    col.send.assert_awaited_once()
    sjs.send.assert_awaited_once()


async def test_a_headline_is_posted_again_after_the_window(make_cog, db):
    # a matchup's "projected lineups" recurs weeks later for a different game
    ch = fake_channel(channel_id=1)
    cog, _ = await make_cog([ch])
    lineups = "Flames at Sharks projected lineups"
    old = datetime.now(UTC) - TITLE_WINDOW - timedelta(minutes=1)
    await db.execute(
        "INSERT INTO feed_posted (channel_id, title_key, posted_at) VALUES (1, ?, ?)",
        (lineups.casefold(), old.isoformat()),
    )
    again = copy("c", "https://www.nhl.com/sharks/news/lineups-2", lineups)
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[again])):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1, "SJS")) == 1


async def test_untitled_entries_are_not_deduped_by_headline(make_cog):
    ch = fake_channel(channel_id=1)
    cog, _ = await make_cog([ch])
    untitled = [copy("a", "https://x/a", ""), copy("b", "https://x/b", "")]
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=untitled)):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(1, 1)) == 2


async def test_backfill_skips_a_second_copy_the_channel_shows(backfill_env, db):
    # the team copy is in the channel; backfill finds both copies in the window
    ch = history_channel(5, "avalanche-feed")
    posted = discord.Embed(url=TEAM_COPY.link, title=RECAP)

    def history(limit, after):
        async def gen():
            yield SimpleNamespace(author=SimpleNamespace(id=BOT_ID), embeds=[posted])

        return gen()

    ch.history = history
    cog, _ = await backfill_env([ch], [LEAGUE_COPY, TEAM_COPY])
    await add_feed(db, URL, 5, "COL")
    assert await cog.backfill(3) == (0, 1, 0)
    ch.send.assert_not_awaited()


async def test_backfill_posts_one_of_two_copies_and_polling_then_skips_the_other(backfill_env, db):
    ch = history_channel(5, "avalanche-feed")
    cog, _ = await backfill_env([ch], [LEAGUE_COPY, TEAM_COPY])
    await add_feed(db, URL, 5, "COL")
    assert await cog.backfill(3) == (1, 1, 0)
    other = copy("d", "https://www.nhl.com/avalanche/news/recap-x6115")
    with patch.object(cog_mod, "poll_feed", AsyncMock(return_value=[other])):
        assert await cog_mod.post_feed(cog.bot, cog.http, feed(9, 5, "COL")) == 0


# --- #news team forwarding (vezina-30e) -------------------------------------


@pytest.fixture
def news_env(db):
    """(cog, guild, #news, {abbrev: team feed channel}) with TOR and BOS feeds."""
    news = fake_channel(names.NEWS, fake_category(names.INFORMATION), channel_id=1)
    feeds = {
        "TOR": fake_channel("maple-leafs-feed", fake_category("Toronto Maple Leafs"), channel_id=2),
        "BOS": fake_channel("bruins-feed", fake_category("Boston Bruins"), channel_id=3),
    }
    guild = fake_guild(channels=[news, *feeds.values()])
    bot = SimpleNamespace(
        config=Config(),
        db=db,
        user=SimpleNamespace(id=BOT_ID),
        get_channel=guild.get_channel,
        quiet_deletes=QuietDeletes(),
    )
    return cog_mod.Feeds(cast(Any, bot)), guild, news, feeds


def forwarded(channel, *, forward_id=None):
    """The forward Discord posts in `channel` (its id: 900 + the channel's)."""
    return SimpleNamespace(id=forward_id or 900 + channel.id, channel=channel)


def news_post(guild, channel, content="", *, roles=(), author_id=5, bot=False, webhook_id=None):
    return SimpleNamespace(
        id=77,
        guild=guild,
        channel=channel,
        content=content,
        role_mentions=[fake_role(n) for n in roles],
        author=SimpleNamespace(id=author_id, bot=bot),
        webhook_id=webhook_id,
        type=discord.MessageType.default,
        forward=AsyncMock(side_effect=lambda target: forwarded(target)),
    )


TOR = "Toronto Maple Leafs"
BOS = "Boston Bruins"


async def test_a_team_role_mention_forwards_the_post_to_its_feed_channel(news_env):
    cog, guild, news, feeds = news_env
    post = news_post(guild, news, "Trade news", roles=[TOR])
    await cog.on_clean_message(cast(Any, post))
    post.forward.assert_awaited_once_with(feeds["TOR"])


async def test_several_teams_get_one_forward_each(news_env):
    cog, guild, news, feeds = news_env
    post = news_post(guild, news, "Trade!", roles=[TOR, BOS, TOR])
    assert await cog.forward_team_mentions(cast(Any, post)) == 2
    assert [c.args[0] for c in post.forward.await_args_list] == [feeds["TOR"], feeds["BOS"]]


async def test_no_team_role_mention_no_forward(news_env):
    cog, guild, news, _ = news_env
    post = news_post(guild, news, "Leafs win", roles=["News"])
    await cog.on_clean_message(cast(Any, post))
    post.forward.assert_not_awaited()


@pytest.mark.parametrize("bot", [False, True])
async def test_a_typed_team_name_is_not_a_mention(news_env, bot):
    """Only the team role's own mention counts, not its name typed after `@`."""
    cog, guild, news, _ = news_env
    news.webhooks = AsyncMock(return_value=[])
    post = news_post(
        guild,
        news,
        "@Toronto Maple Leafs @MapleLeafs @Bruins",
        bot=bot,
        webhook_id=50 if bot else None,
    )
    await (cog.on_message if bot else cog.on_clean_message)(cast(Any, post))
    post.forward.assert_not_awaited()


async def test_only_news_feed_posts_are_forwarded(news_env):
    cog, guild, _, _ = news_env
    general = fake_channel("hockey-general", fake_category(names.COMMUNITY), channel_id=4)
    archived = fake_channel(names.NEWS, fake_category(names.ARCHIVE), channel_id=6)
    for channel in (general, archived):
        post = news_post(guild, channel, roles=[TOR])
        await cog.on_clean_message(cast(Any, post))
        post.forward.assert_not_awaited()


async def test_the_bots_own_posts_are_never_forwarded(news_env):
    cog, guild, news, _ = news_env
    post = news_post(guild, news, roles=[TOR], author_id=BOT_ID, bot=True)
    await cog.on_message(cast(Any, post))
    post.forward.assert_not_awaited()


async def test_a_followed_channels_webhook_post_with_a_team_role_is_forwarded(news_env):
    cog, guild, news, feeds = news_env
    follower = SimpleNamespace(id=50, user=SimpleNamespace(id=1234))  # an admin followed it
    news.webhooks = AsyncMock(return_value=[follower])
    post = news_post(guild, news, "Leafs sign", roles=[TOR], bot=True, webhook_id=50)
    await cog.on_message(cast(Any, post))
    post.forward.assert_awaited_once_with(feeds["TOR"])
    await cog.on_message(cast(Any, post))  # the owner is cached
    news.webhooks.assert_awaited_once()


async def test_a_webhook_post_without_a_team_role_is_not_forwarded(news_env):
    """A followed channel's role mentions are another server's: none resolve here."""
    cog, guild, news, _ = news_env
    news.webhooks = AsyncMock(return_value=[])
    post = news_post(guild, news, "<@&999> Leafs sign", bot=True, webhook_id=50)
    await cog.on_message(cast(Any, post))
    post.forward.assert_not_awaited()


async def test_the_bots_own_webhook_posts_are_not_forwarded(news_env):
    """A post through the bot's own webhook (the bot's own post) is never forwarded."""
    cog, guild, news, _ = news_env
    own = SimpleNamespace(id=60, user=SimpleNamespace(id=BOT_ID))
    news.webhooks = AsyncMock(return_value=[own])
    post = news_post(guild, news, roles=[TOR], bot=True, webhook_id=60)
    await cog.on_message(cast(Any, post))
    post.forward.assert_not_awaited()


async def test_member_posts_wait_for_moderation(news_env):
    """on_message leaves a member's post to on_clean_message (moderation left it up)."""
    cog, guild, news, _ = news_env
    post = news_post(guild, news, roles=[TOR])
    await cog.on_message(cast(Any, post))
    post.forward.assert_not_awaited()


async def test_a_failed_forward_is_logged_and_the_others_still_go(news_env, caplog):
    cog, guild, news, feeds = news_env
    post = news_post(guild, news, roles=[TOR, BOS])
    post.forward = AsyncMock(
        side_effect=[http_error(403, "Missing Access"), forwarded(feeds["BOS"])]
    )
    with caplog.at_level(logging.WARNING):
        assert await cog.forward_team_mentions(cast(Any, post)) == 1
    assert "not forwarded to #maple-leafs-feed" in caplog.text
    assert post.forward.await_args_list[1].args[0] is feeds["BOS"]


async def test_a_team_without_a_feed_channel_is_skipped(news_env, caplog):
    cog, guild, news, _ = news_env
    post = news_post(guild, news, roles=["Seattle Kraken"])
    with caplog.at_level(logging.WARNING):
        assert await cog.forward_team_mentions(cast(Any, post)) == 0
    assert "no #kraken" in caplog.text


async def test_unreadable_webhooks_count_as_not_the_bots(news_env):
    cog, guild, news, feeds = news_env
    news.webhooks = AsyncMock(side_effect=http_error(403, "Missing Permissions"))
    post = news_post(guild, news, roles=[BOS], bot=True, webhook_id=50)
    await cog.on_message(cast(Any, post))
    post.forward.assert_awaited_once_with(feeds["BOS"])


def news_feed_thread() -> Any:
    """A thread titled news, in #hockey-general."""
    thread = MagicMock(spec=discord.Thread)
    thread.name, thread.category = names.NEWS, fake_category(names.HOCKEY)
    return thread


def test_a_thread_titled_news_feed_is_not_news_feed():
    """vezina-gcm.5 (V-33): only the #news text channel counts."""
    news = fake_channel(names.NEWS, fake_category(names.INFORMATION))
    thread = news_feed_thread()
    assert cog_mod.is_news_channel(news)
    assert not cog_mod.is_news_channel(thread)


def test_news_under_its_former_name_still_counts_until_setup_renames_it():
    """vezina-ll0: #news-feed (News) is #news once /setup renames it; until then
    its posts are still forwarded and its feeds still find it."""
    [former] = names.FORMER_NAMES[names.NEWS]
    old = fake_channel(former, fake_category(names.NEWS_CATEGORY), channel_id=4)
    assert cog_mod.is_news_channel(old)
    assert cog_mod.live_feed_channel([old], None) is old
    renamed = fake_channel(names.NEWS, fake_category(names.INFORMATION), channel_id=5)
    assert cog_mod.live_feed_channel([old, renamed], None) is renamed
    assert cog_mod.live_feed_channel([renamed, old], None) is renamed


async def test_a_post_in_a_thread_titled_news_feed_is_not_forwarded(news_env):
    cog, guild, _, _ = news_env
    post = news_post(guild, news_feed_thread(), roles=[TOR])
    await cog.on_clean_message(cast(Any, post))
    await cog.on_message(cast(Any, post))
    post.forward.assert_not_awaited()


# --- forwards deleted with their #news post (vezina-gcm.5, V-38) -------------


async def test_deleting_a_news_feed_post_deletes_its_forwards(news_env):
    cog, guild, news, feeds = news_env
    post = news_post(guild, news, roles=[TOR, BOS])
    assert await cog.forward_team_mentions(cast(Any, post)) == 2
    await cog.on_raw_message_delete(cast(Any, SimpleNamespace(message_id=post.id)))
    for channel in feeds.values():
        channel.get_partial_message.assert_called_once_with(900 + channel.id)
        channel.get_partial_message.return_value.delete.assert_awaited_once()
    quiet = cog.bot.quiet_deletes
    assert quiet.consume(902) and quiet.consume(903)  # housekeeping: #mod-log skips them
    await cog.on_raw_message_delete(cast(Any, SimpleNamespace(message_id=post.id)))
    feeds["TOR"].get_partial_message.assert_called_once()  # forgotten once deleted


async def test_a_bulk_delete_deletes_the_forwards_too(news_env):
    cog, guild, news, feeds = news_env
    post = news_post(guild, news, roles=[TOR])
    await cog.forward_team_mentions(cast(Any, post))
    await cog.on_raw_bulk_message_delete(cast(Any, SimpleNamespace(message_ids={5, post.id})))
    feeds["TOR"].get_partial_message.return_value.delete.assert_awaited_once()
    feeds["BOS"].get_partial_message.assert_not_called()


async def test_deleting_another_message_deletes_no_forward(news_env):
    cog, guild, news, feeds = news_env
    await cog.forward_team_mentions(cast(Any, news_post(guild, news, roles=[TOR])))
    assert await cog.delete_forwards([12345]) == 0
    feeds["TOR"].get_partial_message.assert_not_called()


async def test_forwards_already_gone_or_refused_are_skipped(news_env, caplog):
    cog, guild, news, feeds = news_env
    await cog.forward_team_mentions(cast(Any, news_post(guild, news, roles=[TOR, BOS])))
    feeds["TOR"].get_partial_message.return_value.delete.side_effect = not_found()
    feeds["BOS"].get_partial_message.return_value.delete.side_effect = http_error(403, "no")
    with caplog.at_level(logging.WARNING):
        assert await cog.delete_forwards([77]) == 0
    assert "forward 903 in #bruins-feed not deleted" in caplog.text
    quiet = cog.bot.quiet_deletes
    assert not quiet.consume(902) and not quiet.consume(903)  # a later delete shows


async def test_the_poll_loop_forgets_forwards_of_old_posts(news_env):
    cog, guild, news, feeds = news_env
    now = datetime.now(UTC)
    old_post = news_post(guild, news, roles=[TOR])
    old_post.id = discord.utils.time_snowflake(now - timedelta(days=cog_mod.FORWARDS_KEPT_DAYS + 1))
    new_post = news_post(guild, news, roles=[BOS])
    new_post.id = discord.utils.time_snowflake(now)
    for post in (old_post, new_post):
        await cog.forward_team_mentions(cast(Any, post))
    with patch.object(cog, "poll_all", AsyncMock()):
        await cog.poll_loop.coro(cog)
    assert await cog.delete_forwards([old_post.id, new_post.id]) == 1
    feeds["TOR"].get_partial_message.assert_not_called()
