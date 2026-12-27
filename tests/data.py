"""Test data: recorded responses in tests/fixtures/ and the shipped word lists."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from vezina.moderation.wordlists import Wordlists

FIXTURES = Path(__file__).parent / "fixtures"


def nhl_json(name: str) -> Any:
    """A recorded NHL API response: nhl_json("standings") (the nhl_fixture fixture)."""
    return json.loads((FIXTURES / "nhl" / f"{name}.json").read_text())


def capwages_json(name: str) -> Any:
    """A recorded CapWages API response: capwages_json("quinn-hughes")."""
    return json.loads((FIXTURES / "capwages" / f"{name}.json").read_text())


def shipped_wordlists() -> Wordlists:
    """datasets/ as shipped: not this checkout's custom.txt, which /wordlist
    edits (and a live bot running from the checkout shares)."""
    return replace(Wordlists.load(), custom_add=frozenset(), custom_remove=frozenset())
