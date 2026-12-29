from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_interaction
from vezina import names
from vezina.cogs import links as cog_mod
from vezina.config import Config, LinksConfig
from vezina.linkfix import store

FULL = discord.Permissions(
    manage_webhooks=True, manage_messages=True, send_messages=True, send_messages_in_threads=True
)
_ids = iter(range(1000, 100_000))


def make_bot(db, **links) -> Any:
    config = replace(Config(), links=LinksConfig(**{"enabled": True, **links}))
    return SimpleNamespace(config=config, db=db, tree=MagicMock())


def make_channel(channel_id=77, perms=FULL, thread=False) -> Any:
    channel = MagicMock(spec=discord.Thread if thread else discord.TextChannel)
    channel.id = channel_id
    channel.permissions_for = MagicMock(return_value=perms)
    channel.create_webhook = AsyncMock(return_value=SimpleNamespace(url="https://hook/77"))
    if thread:
        channel.parent = MagicMock(spec=discord.TextChannel, id=78)
        channel.parent.create_webhook = AsyncMock(
            return_value=SimpleNamespace(url="https://hook/78")
        )
    return channel


def make_message(content, channel=None, *, reference=None, attachments=()) -> Any:
    m = MagicMock()
    m.id = next(_ids)
    m.content = content
    m.guild = SimpleNamespace(id=1, me=object())
    m.author = SimpleNamespace(
        id=5, display_name="Alice", display_avatar=SimpleNamespace(url="https://avatar")
    )
    m.webhook_id = None
    m.channel = channel or make_channel()
    m.reference = reference
    m.stickers = []
    m.poll = None
    m.attachments = list(attachments)
    m.reply = AsyncMock(return_value=SimpleNamespace(id=next(_ids)))
    m.edit = AsyncMock()
    m.delete = AsyncMock()
    return m


@pytest.fixture
def sent(monkeypatch):
    """Captures webhook sends; each returns a posted message."""
    calls: list[dict[str, Any]] = []
    posted = SimpleNamespace(id=999, delete=AsyncMock())

    async def fake_send(client, url, **kwargs):
        calls.append({"url": url, **kwargs})
        return posted

    monkeypatch.setattr(cog_mod, "send_webhook", fake_send)
    return SimpleNamespace(calls=calls, posted=posted)


def test_can_repost_rules():
    m = make_message("x")
    assert cog_mod.can_repost(m, FULL, "x")
    assert not cog_mod.can_repost(m, discord.Permissions(manage_messages=True), "x")
    assert not cog_mod.can_repost(m, FULL, "x" * 2001)  # longer once fixed
    m.reference = object()
    assert not cog_mod.can_repost(m, FULL, "x")
    thread = make_channel(thread=True)
    starter = make_message("x", thread)
    starter.id = thread.id
    assert not cog_mod.can_repost(starter, FULL, "x")
    big = make_message("x", attachments=[SimpleNamespace(size=50 * 1024 * 1024)])
    assert not cog_mod.can_repost(big, FULL, "x")


async def test_a_news_feed_post_is_fixed_by_reply_never_reposted(db, sent):
    """vezina-gcm.5 (V-02): cogs.feeds forwards a #news-feed post to each team it
    mentions, one at a time; reposting would delete it under the later forwards."""
    news = make_channel()
    news.name, news.category = names.NEWS_FEED, SimpleNamespace(name=names.NEWS)
    m = make_message("@Leafs trade https://x.com/a/status/1", news)
    assert not cog_mod.can_repost(m, FULL, m.content)
    await cog_mod.Links(make_bot(db)).on_clean_message(m)
    assert sent.calls == []
    m.delete.assert_not_awaited()
    m.reply.assert_awaited_once()


async def test_repost_mode(db, sent):
    cog = cog_mod.Links(make_bot(db))
    m = make_message("look https://x.com/a/status/1?s=20 @everyone")
    await cog.on_clean_message(m)
    (call,) = sent.calls
    assert call["content"] == "look https://fxtwitter.com/a/status/1 @everyone"
    assert call["username"] == "Alice (fixed link)"  # can't pass for staff
    assert call["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert call["thread"] is None
    m.delete.assert_awaited_once()
    m.reply.assert_not_awaited()
    assert await store.author_of(db, 999) == 5
    assert await store.posts_for(db, [m.id]) == [(999, 77)]


async def test_flagged_message_is_fixed_by_reply_even_in_repost_mode(db, sent):
    """Moderation reported it (LOW): the report jumps to the original, so keep it."""
    cog = cog_mod.Links(make_bot(db))
    m = make_message("https://x.com/a/status/1")
    m.reply.return_value = SimpleNamespace(id=555)
    await cog.on_clean_message(m, flagged=True)
    assert sent.calls == []
    m.delete.assert_not_awaited()
    assert m.reply.call_args.args[0] == "https://fxtwitter.com/a/status/1"
    # tracked, so moderation deleting the original later deletes this reply too
    assert await store.posts_for(db, [m.id]) == [(555, 77)]


async def test_repost_in_thread_uses_parent_webhook(db, sent):
    cog = cog_mod.Links(make_bot(db))
    m = make_message("https://x.com/a/status/1", make_channel(thread=True))
    await cog.on_clean_message(m)
    assert sent.calls[0]["thread"] is m.channel
    assert sent.calls[0]["url"] == "https://hook/78"


async def test_original_deleted_meanwhile_retracts_the_copy(db, sent):
    cog = cog_mod.Links(make_bot(db))
    m = make_message("https://x.com/a/status/1")
    m.delete.side_effect = discord.NotFound(MagicMock(status=404), "gone")
    await cog.on_clean_message(m)
    sent.posted.delete.assert_awaited_once()
    assert await store.author_of(db, 999) is None
    m.reply.assert_not_awaited()


async def test_deleted_webhook_falls_back_to_reply_and_is_replaced(db, monkeypatch):
    cog = cog_mod.Links(make_bot(db))
    monkeypatch.setattr(
        cog_mod,
        "send_webhook",
        AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown webhook")),
    )
    m = make_message("https://x.com/a/status/1")
    await cog.on_clean_message(m)
    m.reply.assert_awaited_once()
    m.delete.assert_not_awaited()
    assert await db.kv_get(store.webhook_key(77)) is None


@pytest.mark.parametrize("where", ["create_webhook", "send"])
async def test_webhook_failure_falls_back_to_reply(db, monkeypatch, where):
    cog = cog_mod.Links(make_bot(db))
    error = discord.HTTPException(MagicMock(status=400), "Maximum number of webhooks reached")
    channel = make_channel()
    if where == "create_webhook":
        channel.create_webhook.side_effect = error
    send = AsyncMock(side_effect=error)
    monkeypatch.setattr(cog_mod, "send_webhook", send)
    m = make_message("https://x.com/a/status/1", channel)
    await cog.on_clean_message(m)
    m.reply.assert_awaited_once()
    m.delete.assert_not_awaited()
    assert send.await_count == (where == "send")


async def test_undeletable_original_retracts_the_copy_and_replies(db, sent):
    cog = cog_mod.Links(make_bot(db))
    m = make_message("https://x.com/a/status/1")
    m.delete.side_effect = discord.Forbidden(MagicMock(status=403), "missing permissions")
    await cog.on_clean_message(m)
    sent.posted.delete.assert_awaited_once()
    assert await store.author_of(db, 999) is None
    m.reply.assert_awaited_once()  # the member still gets the fixed link


async def test_falls_back_to_reply_without_webhook_perms(db, sent):
    cog = cog_mod.Links(make_bot(db))
    perms = discord.Permissions(manage_messages=True, send_messages=True)
    m = make_message("https://x.com/a/status/1", make_channel(perms=perms))
    m.reply.return_value = SimpleNamespace(id=555)
    await cog.on_clean_message(m)
    assert sent.calls == []
    assert m.reply.call_args.args[0] == "https://fxtwitter.com/a/status/1"
    assert m.reply.call_args.kwargs["mention_author"] is False
    m.edit.assert_awaited_once_with(suppress=True)  # hide the unfixed preview
    m.delete.assert_not_awaited()
    assert await store.posts_for(db, [m.id]) == [(555, 77)]


async def test_reply_mode_tracking_only_keeps_embed(db, sent):
    cog = cog_mod.Links(make_bot(db, mode="reply"))
    m = make_message("https://youtu.be/abc?si=xyz")
    await cog.on_clean_message(m)
    assert sent.calls == []
    assert m.reply.call_args.args[0] == "https://youtu.be/abc"
    m.edit.assert_not_awaited()  # the YouTube embed is fine: don't hide it


async def test_twitter_proxy_setting(db, sent):
    cog = cog_mod.Links(make_bot(db, twitter_proxy="vxtwitter.com"))
    await cog.on_clean_message(make_message("https://x.com/a/status/1"))
    assert sent.calls[0]["content"] == "https://vxtwitter.com/a/status/1"


@pytest.mark.parametrize(
    "content",
    [
        "no links",
        "https://example.com/clean",
        "<https://x.com/a/status/1>",
        "https://fxtwitter.com/a/status/1",
    ],
)
async def test_ignores_clean_links(db, sent, content):
    m = make_message(content)
    await cog_mod.Links(make_bot(db)).on_clean_message(m)
    assert sent.calls == []
    m.reply.assert_not_awaited()


async def test_disabled_does_nothing(db, sent):
    bot = make_bot(db, enabled=False)
    cog = cog_mod.Links(bot)
    m = make_message("https://x.com/a/status/1")
    await cog.on_clean_message(m)
    assert sent.calls == []
    m.reply.assert_not_awaited()
    bot.tree.add_command.assert_not_called()  # no "Delete fixed link" while off


async def test_no_send_permission_does_nothing(db, sent):
    cog = cog_mod.Links(make_bot(db, mode="reply"))
    m = make_message("https://x.com/a/status/1", make_channel(perms=discord.Permissions.none()))
    await cog.on_clean_message(m)
    m.reply.assert_not_awaited()


async def test_menu_registered_and_removed(db):
    bot = make_bot(db)
    cog = cog_mod.Links(bot)
    bot.tree.add_command.assert_called_once_with(cog.menu)
    await cog.cog_unload()
    bot.tree.remove_command.assert_called_once()


def interaction(bot, user_id, manage_messages=False) -> Any:
    user = SimpleNamespace(id=user_id, roles=[], guild_permissions=discord.Permissions.none())
    return fake_interaction(
        client=bot, user=user, permissions=discord.Permissions(manage_messages=manage_messages)
    )


def said(i) -> str:
    return i.response.send_message.call_args.args[0]


async def test_delete_fixed_permissions(db):
    bot = make_bot(db)
    cog = cog_mod.Links(bot)
    await store.add(db, 999, 1, 77, 5)
    target = MagicMock(id=999, delete=AsyncMock())

    i = interaction(bot, 6)
    await cog.delete_fixed(i, target)
    assert "Only the member" in said(i)
    target.delete.assert_not_awaited()

    i = interaction(bot, 5)
    await cog.delete_fixed(i, target)
    target.delete.assert_awaited_once()
    assert await store.author_of(db, 999) is None

    i = interaction(bot, 5)
    await cog.delete_fixed(i, MagicMock(id=1))
    assert "isn't a fixed-link" in said(i)


async def test_delete_fixed_by_someone_managing_messages(db):
    bot = make_bot(db)
    await store.add(db, 999, 1, 77, 5)
    target = MagicMock(id=999, delete=AsyncMock())
    i = interaction(bot, 6, manage_messages=True)
    await cog_mod.Links(bot).delete_fixed(i, target)
    target.delete.assert_awaited_once()


async def test_deleted_messages_are_forgotten(db):
    cog = cog_mod.Links(make_bot(db))
    await store.add(db, 999, 1, 77, 5)
    await store.add(db, 998, 2, 77, 5)
    await cog.on_raw_message_delete(cast(Any, SimpleNamespace(message_id=999)))
    await cog.on_raw_bulk_message_delete(cast(Any, SimpleNamespace(message_ids={998})))
    assert await store.posts_for(db, [1, 2]) == []
