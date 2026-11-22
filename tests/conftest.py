import json
from pathlib import Path

import pytest

from vezina.db import Database


@pytest.fixture
async def db():
    database = await Database.open(":memory:")
    yield database
    await database.close()


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def nhl_fixture():
    """Load a recorded NHL API response: nhl_fixture('standings')."""
    return lambda name: json.loads((FIXTURES / "nhl" / f"{name}.json").read_text())


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch):
    """Feed URLs are resolved before fetching (SSRF guard); tests have no network,
    so every host resolves to a public address unless a test says otherwise."""
    from vezina.feeds import safe_http

    async def resolve(host, port):
        return ["93.184.215.14"]

    monkeypatch.setattr(safe_http, "resolve_host", resolve)
