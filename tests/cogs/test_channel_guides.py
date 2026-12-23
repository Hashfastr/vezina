import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest

from tests.fakes import FakeChannel, FakeMessage
from vezina import names
from vezina.cogs import channel_guides as cog_mod
from vezina.config import Config
from vezina.layout.guides import HOCKEY_GENERAL, STOCKS_CHAT
from vezina.services.quiet_deletes import QuietDeletes

HOCKEY = SimpleNamespace(name=names.HOCKEY)
STOCKS = SimpleNamespace(name=names.STOCKS)


class GuideMessage(FakeMessage):
    def __init__(self, message_id: int, channel: "GuideChannel", **kwargs) -> None:
        super().__init__(message_id, **kwargs)
        self.pinned = False
        self.type = discord.MessageType.default
        self.reference: Any = None
        self.pin = AsyncMock(side_effect=lambda **kw: channel.pinned(self))


class GuideChannel(FakeChannel):
    """FakeChannel with pins: pinning adds Discord's "pinned a message" notice."""

    def __init__(self, name: str, cid: int, category: Any, *, topic: str | None = None) -> None:
        super().__init__(name, cid, category, first_id=cid * 100, no_pings=True)
        self.topic = topic
        self.edit = AsyncMock(side_effect=lambda **kw: setattr(self, "topic", kw["topic"]))

    async def send(self, content=None, *, embed=None, allowed_mentions=None, **kwargs):  # type: ignore[override]
        sent = await super().send(content, embed=embed, allowed_mentions=allowed_mentions)
        msg = GuideMessage(sent.id, self, embed=embed)
        self.messages[msg.id] = msg
        return msg

    def pinned(self, message: GuideMessage) -> None:
        message.pinned = True
        notice = GuideMessage(self.next_id, self)
        self.next_id += 1
        notice.type = discord.MessageType.pins_add
        notice.reference = SimpleNamespace(message_id=message.id)
        self.messages[notice.id] = notice

    async def history(self, *, limit=None, after=None):
        for message_id in sorted(self.messages):
            if after is None or message_id > after.id:
                yield self.messages[message_id]


@pytest.fixture
def env(db):
    general = GuideChannel(names.GENERAL, 1, HOCKEY)
    stocks = GuideChannel(names.STOCKS_CHAT, 2, STOCKS)
    team_select = GuideChannel(names.TEAM_SELECT, 3, SimpleNamespace(name=names.ROLES))
    guild: Any = SimpleNamespace(text_channels=[general, stocks, team_select])
    bot = SimpleNamespace(db=db, config=Config(), quiet_deletes=QuietDeletes())
    return SimpleNamespace(bot=bot, guild=guild, general=general, stocks=stocks)


async def stored(env, channel_name: str) -> dict:
    return json.loads(await env.bot.db.kv_get(cog_mod.kv_key(channel_name)))


def guide_message(channel: GuideChannel) -> Any:
    return next(m for m in channel.messages.values() if m.embeds)


async def test_posts_pins_and_removes_the_pin_notice(env):
    line = await cog_mod.guides_step(env.bot, env.guild)
    assert line == "Channel guides posted: 2"
    message = guide_message(env.general)
    assert message.pinned
    assert message.embeds[0].title == HOCKEY_GENERAL.title
    assert "<#3>" in message.embeds[0].description  # {#team-select} became a link
    notice = next(m for m in env.general.messages.values() if m.type.name == "pins_add")
    notice.delete.assert_awaited_once()
    assert env.bot.quiet_deletes.consume(notice.id)
    assert await stored(env, names.GENERAL) == {"channel": 1, "message": message.id}


async def test_second_run_changes_nothing(env):
    await cog_mod.guides_step(env.bot, env.guild)
    assert await cog_mod.guides_step(env.bot, env.guild) is None
    message = guide_message(env.general)
    message.edit.assert_not_awaited()
    message.pin.assert_awaited_once()


async def test_changed_text_is_edited_in_place(env):
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.stocks)
    message.embeds[0].description = "old text"
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    message.edit.assert_awaited_once()
    assert message.embeds[0].title == STOCKS_CHAT.title
    assert message.embeds[0].description != "old text"
    assert await stored(env, names.STOCKS_CHAT) == {"channel": 2, "message": message.id}


async def test_deleted_guide_is_posted_again(env):
    await cog_mod.guides_step(env.bot, env.guild)
    old = guide_message(env.general)
    del env.general.messages[old.id]
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides posted: 1"
    new = guide_message(env.general)
    assert new.id != old.id and new.pinned
    assert (await stored(env, names.GENERAL))["message"] == new.id


async def test_unpinned_guide_is_pinned_again(env):
    await cog_mod.guides_step(env.bot, env.guild)
    guide_message(env.general).pinned = False
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides pinned: 1"
    assert guide_message(env.general).pinned


async def test_missing_permission_is_reported_and_others_continue(env):
    env.general.send = AsyncMock(side_effect=discord.Forbidden(AsyncMock(status=403), "no"))
    line = await cog_mod.guides_step(env.bot, env.guild)
    assert line is not None
    assert "Channel guides posted: 1" in line
    assert "⚠️ Couldn't post or pin the guide in #hockey-general" in line
    assert guide_message(env.stocks).pinned


async def test_a_failed_pin_keeps_the_message_and_retries_the_pin(env):
    original = env.general.send

    async def send_unpinnable(*args, **kwargs):
        msg = await original(*args, **kwargs)
        msg.pin = AsyncMock(side_effect=discord.HTTPException(AsyncMock(status=400), "full"))
        return msg

    env.general.send = send_unpinnable
    assert "⚠️" in (await cog_mod.guides_step(env.bot, env.guild) or "")
    message = guide_message(env.general)
    assert (await stored(env, names.GENERAL))["message"] == message.id
    message.pin = AsyncMock()
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides pinned: 1"
    message.pin.assert_awaited_once()
    assert len([m for m in env.general.messages.values() if m.embeds]) == 1


async def test_topics_set_only_where_they_differ(env):
    wanted = "League-wide hockey talk: games, trades and news from the NHL."
    env.stocks.topic = "Trade fake points on team stocks and talk markets."
    assert await cog_mod.topics_step(env.bot, env.guild) == "Channel topics set: 2"
    env.general.edit.assert_awaited_once()
    assert env.general.topic == wanted
    env.stocks.edit.assert_not_awaited()
    assert await cog_mod.topics_step(env.bot, env.guild) is None


async def test_topics_skip_channels_outside_their_spec_category(env):
    env.general.category = SimpleNamespace(name=names.ARCHIVE)
    await cog_mod.topics_step(env.bot, env.guild)
    env.general.edit.assert_not_awaited()
