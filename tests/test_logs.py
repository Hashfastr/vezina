import logging

import pytest

from vezina import logs


@pytest.fixture(autouse=True)
def restore_levels():
    saved = {n: logging.getLogger(n).level for n in ("", *logs.QUIET)}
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
