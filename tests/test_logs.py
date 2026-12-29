import asyncio
import io
import logging
import sys
from typing import Any

import pytest
from aiohttp import web

from vezina import logs
from vezina.web import links


@pytest.fixture(autouse=True)
def restore_levels():
    saved = {n: logging.getLogger(n).level for n in ("", *logs.QUIET, *logs.SECRET)}
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


def test_web_requests_are_not_logged_at_info():
    logging.getLogger().setLevel(logging.INFO)
    logs.configure("INFO")
    for name in logs.QUIET:
        assert not logging.getLogger(name).isEnabledFor(logging.INFO)
        assert logging.getLogger(name).isEnabledFor(logging.WARNING)


def test_debug_keeps_them():
    logging.getLogger().setLevel(logging.DEBUG)
    logs.configure("DEBUG")
    assert logging.getLogger("httpx").isEnabledFor(logging.DEBUG)


def test_level_names_are_case_insensitive(monkeypatch):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])  # as at startup: basicConfig applies the level
    logs.configure("debug")
    assert root.level == logging.DEBUG
    assert logging.getLogger("httpx").isEnabledFor(logging.DEBUG)


def test_discord_secrets_stay_out_of_debug_logs():
    """At DEBUG, discord.py logs webhook URLs with their tokens, request and
    response bodies, and every gateway event (members' message text)."""
    logging.getLogger().setLevel(logging.DEBUG)
    logs.configure("DEBUG")
    for name in ("discord.http", "discord.webhook.async_", "discord.gateway"):
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG), name
        assert logging.getLogger(name).isEnabledFor(logging.INFO), name
    assert logging.getLogger("discord.client").isEnabledFor(logging.DEBUG)


def test_secret_loggers_follow_a_stricter_root_level():
    logging.getLogger().setLevel(logging.WARNING)
    logs.configure("WARNING")
    for name in logs.SECRET:
        assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
        assert logging.getLogger(name).isEnabledFor(logging.WARNING), name


PAGE = "https://bets.example.com"
TOKEN = "AbC-_0123456789abcdefg"  # token-shaped: 22 base64url characters


def logged(record: logging.LogRecord) -> str:
    """`record` as a handler with the BetTokenFilter writes it."""
    handler = logging.StreamHandler(io.StringIO())
    handler.setFormatter(logging.Formatter(logs.FORMAT))
    handler.addFilter(logs.BetTokenFilter(PAGE))
    handler.handle(record)
    stream = handler.stream
    assert isinstance(stream, io.StringIO)
    return stream.getvalue()


def record(name: str, msg: str, *args: object, exc_info: Any = None) -> logging.LogRecord:
    return logging.getLogger(name).makeRecord(name, logging.INFO, "f.py", 1, msg, args, exc_info)


def test_bet_tokens_are_hidden_in_any_loggers_records():
    """A member's link moderation logs (defanged, an argument): never its
    token (vezina-gcm.1, V-01); the rest of the line stays."""
    text = logged(
        record(
            "vezina.cogs.moderation",
            "not checking %s (%s)",
            f"bets[.]example[.]com/{TOKEN}",
            "message 1",
        )
    )
    assert TOKEN not in text
    assert f"not checking bets[.]example[.]com/{links.TOKEN_MASK} (message 1)" in text
    plain = logged(record("vezina.other", "no link here: %d %s", 5, f"/{TOKEN}"))
    assert f"no link here: 5 /{TOKEN}" in plain  # a path alone names no bet link here


def test_a_tracebacks_token_is_hidden_and_the_error_kept():
    try:
        raise ValueError(f"bad line b'GET /{TOKEN} x/api/state HTTP/1.1'")
    except ValueError:
        exc_info = sys.exc_info()
    text = logged(
        record("aiohttp.server", "Error handling request from %s", "127.0.0.1", exc_info=exc_info)
    )
    assert TOKEN not in text
    assert "Error handling request from 127.0.0.1" in text
    assert f"ValueError: bad line b'GET /{links.TOKEN_MASK} x/api/state HTTP/1.1'" in text


def test_a_record_the_filter_cant_read_is_logged_as_is():
    broken = record("vezina.x", "%d", "not a number")
    assert logs.BetTokenFilter(PAGE).filter(broken) is True
    assert broken.msg == "%d" and broken.args == ("not a number",)


def test_configure_puts_the_filter_on_every_handler_once(monkeypatch):
    root = logging.getLogger()
    handler = logging.StreamHandler(io.StringIO())
    monkeypatch.setattr(root, "handlers", [handler])
    logs.configure("INFO", PAGE)
    logs.configure("INFO", PAGE)
    assert [type(f) for f in handler.filters] == [logs.BetTokenFilter]
    monkeypatch.setattr(root, "handlers", [plain := logging.StreamHandler(io.StringIO())])
    logs.configure("INFO")  # no [web] public_url: nothing to hide
    assert plain.filters == []


async def test_a_malformed_requests_line_is_logged_without_its_token(monkeypatch):
    """aiohttp.server logs a request it can't parse at ERROR, its raw request
    line in the traceback (rc8 review P4-4): the token is hidden, the error
    still shows."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(logs.FORMAT))
    handler.addFilter(logs.BetTokenFilter(PAGE))
    monkeypatch.setattr(logging.getLogger(), "handlers", [handler])
    runner = web.AppRunner(web.Application(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = runner.addresses[0][1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"GET /{TOKEN} x/api/state HTTP/1.1\r\nHost: a\r\n\r\n".encode())
        await writer.drain()
        assert (await reader.read(100)).startswith(b"HTTP/1.0 400")
        writer.close()
    finally:
        await runner.cleanup()
    text = stream.getvalue()
    assert "ERROR aiohttp.server: Error handling request" in text
    assert f"/{links.TOKEN_MASK} x/api/state" in text and TOKEN not in text
