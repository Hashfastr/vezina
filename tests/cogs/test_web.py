import asyncio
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

from tests.cogs.moderation_helpers import fake_message
from tests.fakes import forbidden, member, not_found
from vezina import logs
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


async def test_web_off_registers_no_cog_and_turns_every_link_off(db, caplog):
    assert Config().web.enabled is False
    bot = make_bot(Config())
    bot.db = db
    draft = await links.create(db, 1, datetime.now(UTC), 24)
    with caplog.at_level(logging.INFO, logger="vezina.cogs.web"):
        await web_cog.setup(bot)
    assert bot.get_cog("Web") is None
    # nothing revokes a link posted while [web] is off: none may come back live
    assert await links.lookup(db, draft, datetime.now(UTC)) is None
    assert "[web] is off: turned off 1 bet links" in caplog.text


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


async def test_the_listener_logs_no_request(caplog):
    """aiohttp's access log is off: a bet link's path is its secret."""
    bot = make_bot(WEB_ON)
    await web_cog.setup(bot)
    cog = bot.get_cog("Web")
    assert cog is not None and cog.runner is not None
    port = cog.runner.addresses[0][1]
    try:
        with caplog.at_level(logging.DEBUG, logger="aiohttp.access"):
            async with (
                aiohttp.ClientSession() as session,
                session.get(f"http://127.0.0.1:{port}/healthz") as response,
            ):
                assert response.status == 200
    finally:
        await bot.remove_cog("Web")
    assert not [r for r in caplog.records if r.name == "aiohttp.access"]


async def test_a_half_sent_request_is_dropped_after_the_keepalive(monkeypatch):
    """A connection that never completes its request is closed after
    KEEPALIVE_SECONDS, not aiohttp's default hour."""
    assert web_cog.KEEPALIVE_SECONDS == 75
    monkeypatch.setattr(web_cog, "KEEPALIVE_SECONDS", 0.3)
    bot = make_bot(WEB_ON)
    await web_cog.setup(bot)
    cog = bot.get_cog("Web")
    assert cog is not None and cog.runner is not None
    port = cog.runner.addresses[0][1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\n")  # no blank line: never ends
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), timeout=5) == b""  # closed
        writer.close()
    finally:
        await bot.remove_cog("Web")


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
    message.author.send.assert_awaited_once_with(
        "That was your private bet link, so I removed it and turned it off. "
        "Open /bet for a new one."
    )
    assert token not in caplog.text
    assert links.short(links.token_hash(token)) in caplog.text


def test_a_placed_bets_link_is_not_sent_to_bet_for_a_new_one():
    placed = [links.RevokedLink(user_id=1, parlay_id=5)]
    assert web_cog.posted_link_notice(placed, 1, removed=True) == (
        "That was the private link to your placed bet, so I removed it and turned it off. "
        "Your bet still counts, but that page is gone for good."
    )
    # their slip's link too: /bet makes a new one of that
    both = [*placed, links.RevokedLink(user_id=1, parlay_id=None)]
    assert "Open /bet" in web_cog.posted_link_notice(both, 1, removed=True)
    assert web_cog.posted_link_notice(placed, 2, removed=False) == (
        "That was someone's private bet link, so I turned it off (I couldn't remove your message)."
    )


async def test_own_and_someone_elses_links_in_one_message(cog, db):
    mine = await links.create(db, 1, datetime.now(UTC), 24)
    theirs = await links.create(db, 2, datetime.now(UTC), 24)
    message = posted(f"bets.example.com/{theirs} vs bets.example.com/{mine}")
    await cog.on_clean_message(message)
    assert await links.lookup(db, mine, datetime.now(UTC)) is None
    assert await links.lookup(db, theirs, datetime.now(UTC)) is None
    message.delete.assert_awaited_once()
    message.author.send.assert_awaited_once_with(
        web_cog.POSTED_OWN_LINK.format(done=web_cog.REMOVED)
    )


async def test_a_forwarded_link_is_removed_and_turned_off(cog, db):
    token = await links.create(db, 2, datetime.now(UTC), 24)
    snapshot = SimpleNamespace(content=f"https://bets.example.com/{token}", embeds=[])
    message = posted("", message_snapshots=[snapshot])
    await cog.on_clean_message(message)
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    message.delete.assert_awaited_once()


async def test_a_token_shaped_link_to_no_link_is_left_up(cog, db):
    message = posted(f"https://bets.example.com/{links.new_token()}")
    await cog.on_clean_message(message)
    message.delete.assert_not_awaited()
    message.author.send.assert_not_awaited()


async def test_someone_elses_link_is_removed_and_turned_off(cog, db):
    token = await links.create(db, 2, datetime.now(UTC), 24)
    message = posted(f"look bets.example.com/{token}", author_id=1)
    await cog.on_clean_message(message, flagged=True)
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    message.delete.assert_awaited_once()
    message.author.send.assert_awaited_once_with(
        "That was someone's private bet link, so I removed it and turned it off."
    )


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
    # and its link preview's edit: still one DM
    await cog.on_raw_message_edit(SimpleNamespace(message=message))
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    # it wasn't removed: told so, once
    message.author.send.assert_awaited_once_with(
        "That was your private bet link, so I turned it off "
        "(I couldn't remove your message). Open /bet for a new one."
    )
    assert "could not delete message 555 showing bet links" in caplog.text
    assert token not in caplog.text
    # not deleted: a moderator's later delete of it must show in #mod-log
    assert not cog.bot.quiet_deletes.consume(message.id)


# ---- on_message: every guild message, whatever moderation does with it ----------


@pytest.mark.parametrize("attrs", [{}, {"webhook_id": 4}, {"bot": True}])
async def test_any_guild_message_showing_a_link_turns_it_off(cog, db, attrs, caplog):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    message = posted(f"https://bets.example.com:443/{token}", **attrs)
    message.author.bot = attrs.get("bot", False)
    with caplog.at_level(logging.INFO, logger="vezina.cogs.web"):
        await cog.on_message(message)
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    message.delete.assert_not_awaited()  # moderation's call, or on_clean_message's
    message.author.send.assert_not_awaited()
    assert f"bet link {links.short(links.token_hash(token))} shown in message 555" in caplog.text
    assert token not in caplog.text


async def test_the_bots_own_messages_and_dms_keep_their_links(cog, db):
    token = await links.create(db, 1, datetime.now(UTC), 24)
    cog.bot._connection.user = SimpleNamespace(id=1)  # the bot posts as member 1 here
    await cog.on_message(posted(f"https://bets.example.com/{token}"))
    await cog.on_message(posted(f"https://bets.example.com/{token}", author_id=2, guild=None))
    assert await links.lookup(db, token, datetime.now(UTC)) is not None


async def test_a_link_in_a_message_moderation_removes_is_turned_off(moderation_env, db, caplog):
    """HIGH: moderation deletes the message and dispatches no clean_message;
    the Web cog's on_message turns the link off all the same, and neither the
    report nor the VirusTotal skip log (through the logs' BetTokenFilter)
    shows the token (vezina-gcm.1, V-01)."""
    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(logs.BetTokenFilter(WEB_ON.web.public_url))
    env = moderation_env
    env.bot.config = WEB_ON
    env.bot.user = None
    token = await links.create(db, env.author.id, datetime.now(UTC), 24)
    message = fake_message(
        env.author, env.guild, env.general, f"badword look https://bets.example.com/{token}"
    )
    message.webhook_id = None
    await env.cog.on_message(message)
    await web_cog.Web(env.bot).on_message(message)
    env.bot.dispatch.assert_not_called()  # no clean_message
    assert await links.lookup(db, token, datetime.now(UTC)) is None
    report = str(env.reports.send.await_args.kwargs["embed"].to_dict())
    assert "badword" in report and token not in report
    assert links.TOKEN_MASK in report
    assert f"/{links.TOKEN_MASK} (message {message.id}" in caplog.text  # not checking it
    assert token not in caplog.text


async def test_moderation_never_logs_a_clean_messages_token(moderation_env, db, caplog):
    env = moderation_env
    env.bot.config = WEB_ON
    token = await links.create(db, env.author.id, datetime.now(UTC), 24)
    message = fake_message(env.author, env.guild, env.general, f"bets.example.com/{token}")
    caplog.handler.addFilter(logs.BetTokenFilter(WEB_ON.web.public_url))
    with caplog.at_level(logging.INFO):
        await env.cog.on_message(message)  # VirusTotal off: logged unchecked
    assert f"bets[.]example[.]com/{links.TOKEN_MASK}" in caplog.text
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
