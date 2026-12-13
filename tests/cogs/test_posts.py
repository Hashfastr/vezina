import json
from types import SimpleNamespace
from typing import Any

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


async def test_missing_file_or_channel(env):
    assert "Can't read" in await cog_mod.publish(env.bot, env.guild, "announcement")
    write(env, "x")
    env.guild.text_channels = []
    assert "not found" in await cog_mod.publish(env.bot, env.guild, "announcement")
