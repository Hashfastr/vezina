import logging

import pytest

from vezina import logs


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
