import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import FakeChannel, FakeMessage
from vezina.cogs import posts as cog_mod
from vezina.config import Config, PostsConfig


class PostChannel(FakeChannel):
    """FakeChannel whose sends keep their text (for edits) and accept send kwargs."""

    async def send(self, content=None, **kwargs):  # type: ignore[override]
        msg: Any = FakeMessage(self.next_id)
        msg.content = content
        self.next_id += 1
        self.messages[msg.id] = msg
        self.sent.append(content)
        return msg


@pytest.fixture
def env(db, tmp_path):
    channel = PostChannel("announcements", cid=3)
    guild: Any = SimpleNamespace(text_channels=[channel])
    bot = SimpleNamespace(db=db, config=Config(posts=PostsConfig(dir=str(tmp_path))))
    return SimpleNamespace(bot=bot, guild=guild, channel=channel, dir=tmp_path)


def write(env, text):
    (env.dir / "announcement.md").write_text(text)


async def stored(env):
    return json.loads(await env.bot.db.kv_get("posts:announcement"))


async def test_first_post_then_edit_in_place(env):
    write(env, "one\n---\ntwo")
    report = await cog_mod.publish(env.bot, env.guild, "announcement")
    assert "2 new" in report
    assert env.channel.sent == ["one", "two"]
    first = await stored(env)

    write(env, "one\n---\nTWO")
    report = await cog_mod.publish(env.bot, env.guild, "announcement")
    assert "1 edited, 0 new, 0 removed" in report
    assert await stored(env) == first
    env.channel.messages[first["messages"][1]].edit.assert_awaited_once()


async def test_shrinking_deletes_surplus(env):
    write(env, "a\n---\nb\n---\nc")
    await cog_mod.publish(env.bot, env.guild, "announcement")
    ids = (await stored(env))["messages"]
    write(env, "a")
    assert "2 removed" in await cog_mod.publish(env.bot, env.guild, "announcement")
    env.channel.messages[ids[2]].delete.assert_awaited_once()
    assert (await stored(env))["messages"] == ids[:1]


async def test_hand_deleted_message_means_a_fresh_post(env):
    write(env, "a\n---\nb")
    await cog_mod.publish(env.bot, env.guild, "announcement")
    ids = (await stored(env))["messages"]
    del env.channel.messages[ids[1]]
    await cog_mod.publish(env.bot, env.guild, "announcement")
    assert env.channel.sent == ["a", "b", "a", "b"]
    env.channel.messages[ids[0]].delete.assert_awaited_once()


async def test_a_failed_send_part_way_leaves_nothing_untracked(env):
    """A send failing mid-document (a 5xx, a rate-limit timeout): the parts
    already sent are kept track of, so the rerun edits them and sends only
    the rest instead of posting the document twice."""
    write(env, "a\n---\nb\n---\nc")
    send = env.channel.send
    calls = 0

    async def flaky(content=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise discord.HTTPException(MagicMock(status=500), "Internal Server Error")
        return await send(content, **kwargs)

    env.channel.send = flaky
    with pytest.raises(discord.HTTPException):
        await cog_mod.publish(env.bot, env.guild, "announcement")
    assert (await stored(env))["messages"] == list(env.channel.messages)  # "a"
    report = await cog_mod.publish(env.bot, env.guild, "announcement")
    assert "0 edited, 2 new, 0 removed" in report
    assert env.channel.sent == ["a", "b", "c"]
    assert (await stored(env))["messages"] == list(env.channel.messages)


async def test_the_document_goes_to_the_live_channel_not_an_archived_namesake(env):
    """After archiving #announcements and /setup, there are two: the archived one
    (mods only) is neither posted in nor linked to."""
    archived = PostChannel("announcements", cid=9, category=SimpleNamespace(name="Archive"))
    rules = PostChannel("rules", cid=4, category=SimpleNamespace(name="Information"))
    old_rules = PostChannel("rules", cid=8, category=SimpleNamespace(name="Archive"))
    env.guild.text_channels = [archived, old_rules, env.channel, rules]
    write(env, "Read {#rules} first.")
    await cog_mod.publish(env.bot, env.guild, "announcement")
    assert archived.sent == [] and env.channel.sent == ["Read <#4> first."]


async def test_missing_file_or_channel(env):
    assert "Can't read" in await cog_mod.publish(env.bot, env.guild, "announcement")
    write(env, "x")
    env.guild.text_channels = []
    assert "not found" in await cog_mod.publish(env.bot, env.guild, "announcement")


async def test_setup_posts_the_exile_document(tmp_path, monkeypatch):
    bot: Any = SimpleNamespace(config=Config(posts=PostsConfig(dir=str(tmp_path))))
    published = AsyncMock(return_value="exile in #exile: 1 message(s)")
    monkeypatch.setattr(cog_mod, "publish", published)
    guild: Any = "guild"
    assert await cog_mod.auto_documents_step(bot, guild) is None  # no file: nothing
    (tmp_path / "exile.md").write_text("You're in exile. /feedback to appeal.")
    assert await cog_mod.auto_documents_step(bot, guild) == "exile in #exile: 1 message(s)"
    published.assert_awaited_once_with(bot, "guild", "exile")


def test_shipped_exile_document_posts():
    from pathlib import Path

    from vezina.posts import split_document

    parts = split_document((Path(__file__).parents[2] / "content" / "exile.md").read_text())
    assert len(parts) == 1 and "/feedback" in parts[0] and "<!--" not in parts[0]
