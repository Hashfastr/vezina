import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest

from tests.fakes import FakeChannel, FakeMessage
from vezina import names
from vezina.cogs import channel_guides as cog_mod
from vezina.config import Config, OddsConfig, ParlaysConfig
from vezina.layout.guides import (
    HOCKEY_GENERAL,
    THE_BOOKS,
    THE_BOOKS_NO_BETTING,
)
from vezina.services.quiet_deletes import QuietDeletes

BOT_USER = SimpleNamespace(id=99)
MEMBER = SimpleNamespace(id=42)
HOCKEY = SimpleNamespace(name=names.HOCKEY)
STOCKS = SimpleNamespace(name=names.STOCKS)


class GuideMessage(FakeMessage):
    def __init__(self, message_id: int, channel: "GuideChannel", **kwargs) -> None:
        super().__init__(message_id, **kwargs)
        self.pinned = False
        self.author = BOT_USER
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
        """Like Discord's: newest first, or the oldest after `after`."""
        ids = sorted(self.messages) if after else sorted(self.messages, reverse=True)
        ids = [i for i in ids if after is None or i > after.id]
        for message_id in ids[:limit]:
            yield self.messages[message_id]

    async def pins(self, *, limit=50):
        newest = [self.messages[i] for i in sorted(self.messages, reverse=True)]
        pinned = [m for m in newest if getattr(m, "pinned", False)]
        for message in pinned[:limit]:
            yield message

    def chatter(self, count: int) -> None:
        """`count` members' messages, newest last."""
        for _ in range(count):
            message = GuideMessage(self.next_id, self)
            message.author = MEMBER
            self.messages[message.id] = message
            self.next_id += 1


@pytest.fixture
def env(db):
    general = GuideChannel(names.GENERAL, 1, HOCKEY)
    stocks = GuideChannel(names.THE_BOOKS, 2, STOCKS)
    team_select = GuideChannel(names.TEAM_SELECT, 3, SimpleNamespace(name=names.INFORMATION))
    guild: Any = SimpleNamespace(text_channels=[general, stocks, team_select])
    bot = SimpleNamespace(db=db, config=Config(), quiet_deletes=QuietDeletes(), user=BOT_USER)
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


async def test_guide_links_skip_an_archived_namesake(env):
    """After archiving #team-select and /setup there are two: {#team-select}
    links the live one, not the mods-only copy in Archive."""
    archived = GuideChannel(names.TEAM_SELECT, 9, SimpleNamespace(name=names.ARCHIVE))
    env.guild.text_channels.append(archived)
    await cog_mod.guides_step(env.bot, env.guild)
    description = guide_message(env.general).embeds[0].description
    assert "<#3>" in description and "<#9>" not in description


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
    assert message.embeds[0].title == THE_BOOKS_NO_BETTING.title  # [parlays] off by default
    assert message.embeds[0].description != "old text"
    assert await stored(env, names.THE_BOOKS) == {"channel": 2, "message": message.id}


async def test_stocks_guide_points_at_betting_only_while_parlays_are_enabled(env):
    """vezina-cdq: with [parlays] enabled = false no /bet or /balance exists,
    so #the-books guide leaves betting out; turning it on edits it in place."""
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.stocks)
    off = message.embeds[0].description
    assert message.embeds[0].title == THE_BOOKS_NO_BETTING.title
    assert "/bet" not in off and "/balance" not in off and "/stocks buy" in off
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True))
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    assert guide_message(env.stocks) is message  # the same pinned message, edited
    assert message.embeds[0].title == THE_BOOKS.title
    assert "`/bet`" in message.embeds[0].description


async def test_stocks_guide_points_at_player_props_only_while_they_are_offered(env):
    """Betting on with no Odds API key (or no [odds] prop_markets): /props
    only says they aren't offered, so the guide leaves them out."""
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True))  # no api_key
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.stocks)
    off = message.embeds[0].description
    assert "/props" not in off and "`/bet`" in off
    keyed = OddsConfig(api_key="k")
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True), odds=keyed)
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    assert guide_message(env.stocks) is message
    assert "`/props`" in message.embeds[0].description
    no_markets = OddsConfig(api_key="k", prop_markets=())
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True), odds=no_markets)
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    assert message.embeds[0].description == off


async def test_renamed_channel_keeps_its_pinned_guide(env):
    """vezina-ftg: the guide pinned while #the-books had its former name is
    stored under that name's key; after /setup renames the channel, the pinned
    guide is adopted (same title) and kept up to date, never posted twice."""
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.stocks)
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    await env.bot.db.kv_set(cog_mod.kv_key(former), json.dumps(await stored(env, names.THE_BOOKS)))
    await env.bot.db.kv_delete(cog_mod.kv_key(names.THE_BOOKS))
    message.embeds[0].description = "old text"
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    assert [m for m in env.stocks.messages.values() if m.embeds] == [message]
    assert await stored(env, names.THE_BOOKS) == {"channel": 2, "message": message.id}


async def test_the_1_1_guide_is_updated_in_place_after_the_rename(env):
    """vezina-gcm.5 (V-03): 1.1 pinned "Stocks: channel guide" in #stocks-chat
    (stored under that name's key); 1.2 with betting on titles it differently.
    The stored message is edited in place, never a second guide pinned."""
    await cog_mod.guides_step(env.bot, env.guild)  # betting off: the 1.1 title
    message = guide_message(env.stocks)
    assert message.embeds[0].title == THE_BOOKS_NO_BETTING.title
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    await env.bot.db.kv_set(cog_mod.kv_key(former), json.dumps(await stored(env, names.THE_BOOKS)))
    await env.bot.db.kv_delete(cog_mod.kv_key(names.THE_BOOKS))
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True))
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    assert [m for m in env.stocks.messages.values() if m.embeds] == [message]
    assert message.embeds[0].title == THE_BOOKS.title
    assert await stored(env, names.THE_BOOKS) == {"channel": 2, "message": message.id}
    assert await env.bot.db.kv_get(cog_mod.kv_key(former)) is None


async def test_lost_guide_id_adopts_a_pinned_guide_of_another_variant(env):
    """With the id lost, a pinned guide under another variant's title (betting
    was off) is adopted and edited, not left beside a new one."""
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.stocks)
    await env.bot.db.kv_delete(cog_mod.kv_key(names.THE_BOOKS))
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True))
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides updated: 1"
    assert [m for m in env.stocks.messages.values() if m.embeds] == [message]
    assert message.embeds[0].title == THE_BOOKS.title


async def test_moderators_guide_names_the_betting_commands_only_with_betting_on(env):
    """vezina-gcm.5 (V-36): /bet-void and /bet-status exist only with [parlays] enabled."""
    mods = GuideChannel(names.MODERATORS, 4, SimpleNamespace(name=names.STAFF))
    env.guild.text_channels.append(mods)
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(mods)
    assert "/bet-void" not in message.embeds[0].description
    env.bot.config = Config(parlays=ParlaysConfig(enabled=True))
    await cog_mod.guides_step(env.bot, env.guild)
    assert guide_message(mods) is message
    assert "`/bet-void`" in message.embeds[0].description
    assert "`/bet-status`" in message.embeds[0].description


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


async def test_repin_in_a_busy_channel_still_removes_the_pin_notice(env):
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.general)
    message.pinned = False
    env.general.chatter(20)  # many messages since the guide
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides pinned: 1"
    notices = [m for m in env.general.messages.values() if m.type.name == "pins_add"]
    assert len(notices) == 2
    for notice in notices:
        notice.delete.assert_awaited_once()


async def test_lost_guide_id_adopts_the_pinned_guide(env):
    await cog_mod.guides_step(env.bot, env.guild)
    message = guide_message(env.general)
    await env.bot.db.kv_set(cog_mod.kv_key(names.GENERAL), "{}")
    assert await cog_mod.guides_step(env.bot, env.guild) is None  # nothing posted
    assert [m for m in env.general.messages.values() if m.embeds] == [message]
    assert await stored(env, names.GENERAL) == {"channel": 1, "message": message.id}


async def test_lost_guide_id_ignores_others_pins(env):
    env.general.chatter(1)
    other = env.general.messages[max(env.general.messages)]
    other.author = MEMBER
    other.embeds = [discord.Embed(title=HOCKEY_GENERAL.title)]
    other.pinned = True  # a member's message with the same title
    assert await cog_mod.guides_step(env.bot, env.guild) == "Channel guides posted: 2"
    assert (await stored(env, names.GENERAL))["message"] != other.id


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
    env.stocks.topic = "Trade fake points on team stocks and talk markets."  # [parlays] off
    assert await cog_mod.topics_step(env.bot, env.guild) == "Channel topics set: 2"
    env.general.edit.assert_awaited_once()
    assert env.general.topic == wanted
    env.stocks.edit.assert_not_awaited()
    assert await cog_mod.topics_step(env.bot, env.guild) is None


async def test_topics_skip_channels_outside_their_spec_category(env):
    env.general.category = SimpleNamespace(name=names.ARCHIVE)
    await cog_mod.topics_step(env.bot, env.guild)
    env.general.edit.assert_not_awaited()


def test_layout_channel_finds_it_in_its_category_under_a_former_name():
    """Right after /setup renamed Stocks, the cache may still show the old name."""
    [former] = names.FORMER_NAMES[names.STOCKS]
    books = SimpleNamespace(name=names.THE_BOOKS, category=SimpleNamespace(name=former))
    elsewhere = SimpleNamespace(name=names.THE_BOOKS, category=HOCKEY)
    guild = SimpleNamespace(text_channels=[elsewhere, books])
    assert cog_mod.layout_channel(guild, names.STOCKS, names.THE_BOOKS) is books
    assert cog_mod.layout_channel(guild, names.GAMES, names.THE_BOOKS) is None
