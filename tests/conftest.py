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
