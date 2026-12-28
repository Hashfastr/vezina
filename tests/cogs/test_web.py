import logging
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
from discord.ext import commands

from tests.fakes import forbidden, member, not_found
from vezina.cogs import web as web_cog
from vezina.config import Config, ParlaysConfig, WebConfig
from vezina.services.quiet_deletes import QuietDeletes
from vezina.web import links

# port 0: any free port (the config itself takes 1 to 65535)
WEB_ON = Config(
    parlays=ParlaysConfig(enabled=True),
    web=WebConfig(enabled=True, port=0, public_url="https://bets.example.com"),
)


def make_bot(config: Config) -> Any:
    bot: Any = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    bot.config = config
    return bot


async def test_web_off_registers_no_cog():
    assert Config().web.enabled is False
    bot = make_bot(Config())
    await web_cog.setup(bot)
    assert bot.get_cog("Web") is None


async def test_web_on_serves_the_page_until_unloaded(caplog):
    bot = make_bot(WEB_ON)
    with caplog.at_level(logging.INFO, logger="vezina.cogs.web"):
        await web_cog.setup(bot)
    cog = bot.get_cog("Web")
    assert cog is not None and cog.runner is not None
    host, port = cog.runner.addresses[0][:2]
    assert host == "127.0.0.1"
    assert f"bet page listening on http://127.0.0.1:{port}" in caplog.text
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{port}/healthz") as response:
            assert (response.status, await response.text()) == (200, "ok")
        await bot.remove_cog("Web")
        assert cog.runner is None
        with socket.socket() as probe:  # nothing listens there any more
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # past TIME_WAIT
            probe.bind(("127.0.0.1", port))


async def test_a_busy_port_is_logged_and_the_bot_carries_on(caplog):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        config = replace(WEB_ON, web=replace(WEB_ON.web, port=port))
        bot = make_bot(config)
        await web_cog.setup(bot)  # must not raise: the rest of the bot keeps running
    cog = bot.get_cog("Web")
    assert cog is not None and cog.runner is None
    assert f"could not listen on 127.0.0.1:{port}" in caplog.text
    await bot.remove_cog("Web")  # nothing to stop


async def test_the_cleanup_loop_runs_while_the_cog_is_loaded():
    bot = make_bot(WEB_ON)
    await web_cog.setup(bot)
    cog = bot.get_cog("Web")
    assert cog is not None and cog.cleanup_loop.is_running()
    assert cog.cleanup_loop.hours == web_cog.CLEANUP_HOURS == 1
    await bot.remove_cog("Web")
    assert not cog.cleanup_loop.is_running()


# ---- bet links posted in the guild ---------------------------------------------


def posted(content: str, author_id: int = 1, **attrs: Any) -> Any:
    """A member's guild message."""
    author = member(author_id)
    author.send = AsyncMock()
    message = SimpleNamespace(
        id=555,
        content=content,
        guild=object(),
        webhook_id=None,
        author=author,
        channel=SimpleNamespace(id=9),
        delete=AsyncMock(),
    )
    vars(message).update(attrs)
    return message


@pytest.fixture
def cog(db) -> Any:
    bot = make_bot(WEB_ON)
    bot.db = db
    bot.quiet_deletes = QuietDeletes()
    return web_cog.Web(bot)


async def test_a_member_posting_their_link_loses_it_and_is_told(cog, db, caplog):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"why won't this place? https://bets.example.com/{token}")
    with caplog.at_level(logging.DEBUG):
        await cog.on_clean_message(message)
    assert await links.lookup(db, token, datetime.now(UTC)) is None  # turned off
    message.delete.assert_awaited_once()
    assert cog.bot.quiet_deletes.consume(message.id)  # #mod-log skips it
    message.author.send.assert_awaited_once_with(web_cog.POSTED_OWN_LINK)
    assert token not in caplog.text
    assert links.short(links.token_hash(token)) in caplog.text


async def test_someone_elses_link_is_removed_and_turned_off(cog, db):
    token = await links.create(db, 2, datetime.now(UTC), 24)
    message = posted(f"look bets.example.com/{token}", author_id=1)
    await cog.on_clean_message(message, flagged=True)
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    message.delete.assert_awaited_once()
    message.author.send.assert_awaited_once_with(web_cog.POSTED_SOMEONES_LINK)


async def test_an_edit_that_adds_a_link_is_handled_too(cog, db):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"edited: https://bets.example.com/{token}")
    await cog.on_raw_message_edit(SimpleNamespace(message=message))
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    message.delete.assert_awaited_once()


@pytest.mark.parametrize(
    ("content", "attrs"),
    [
        ("https://bets.example.com/static/style.css and https://example.com/{token}", {}),
        ("https://bets.example.com/{token}", {"guild": None}),  # a DM
        ("https://bets.example.com/{token}", {"webhook_id": 4}),
    ],
)
async def test_messages_without_a_members_bet_link_are_left_alone(cog, db, content, attrs):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(content.format(token=token), **attrs)
    await cog.on_clean_message(message)
    message.delete.assert_not_awaited()
    assert await links.lookup(db, token, datetime.now(UTC)) is not None


async def test_a_bots_message_is_left_alone(cog, db):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"https://bets.example.com/{token}")
    message.author.bot = True
    await cog.on_clean_message(message)
    message.delete.assert_not_awaited()


async def test_a_message_gone_already_gets_no_dm(cog, db):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"https://bets.example.com/{token}", delete=AsyncMock(side_effect=not_found()))
    await cog.on_clean_message(message)
    assert await links.lookup(db, token, datetime.now(UTC)) is None  # off all the same
    message.author.send.assert_not_awaited()


async def test_a_message_that_cant_be_deleted_still_loses_its_link(cog, db, caplog):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"https://bets.example.com/{token}", delete=AsyncMock(side_effect=forbidden()))
    await cog.on_clean_message(message)
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    message.author.send.assert_not_awaited()  # it wasn't removed: no "I removed it"
    assert "could not delete message 555 showing bet links" in caplog.text
    assert token not in caplog.text


async def test_closed_dms_are_only_logged(cog, db, caplog):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"https://bets.example.com/{token}")
    message.author.send.side_effect = forbidden()
    with caplog.at_level(logging.INFO):
        await cog.on_clean_message(message)
    message.delete.assert_awaited_once()
    assert "could not DM 1 about the bet link they posted" in caplog.text


async def test_cleanup_deletes_the_dead_links(db, caplog):
    bot = make_bot(WEB_ON)
    bot.db = db
    now = datetime.now(UTC)
    live = await links.create(db, 1, now, 24)
    await links.create(db, 1, now - timedelta(hours=25), 24)
    cog = web_cog.Web(bot)
    with caplog.at_level(logging.INFO, logger="vezina.cogs.web"):
        await cog.cleanup_loop.coro(cog)
    rows = await db.fetchall("SELECT token_hash FROM bet_links")
    assert [r["token_hash"] for r in rows] == [links.token_hash(live)]
    assert "deleted 1 expired bet links" in caplog.text
