"""The bet page's script (vezina/web/static/page.js) run in node against a
fake DOM and a scripted API (tests/web/page_dom.mjs). The API's answers are
built with vezina.web.api's own JSON shapes. Skipped without node."""

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from vezina.odds.cache import Event, Price, Quote
from vezina.parlays import tree
from vezina.parlays.draft import Draft
from vezina.parlays.offers import offer_key, offers
from vezina.parlays.rules import MONEYLINE
from vezina.web import api
from vezina.web.app import STATIC_DIR

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = Path(__file__).parent / "page_dom.mjs"
A, B = 2026020500, 2026020501  # BOS @ TOR, COL @ MIN
TOR_ML = f"{A}:ml:TOR:"
COL_ML = f"{B}:ml:COL:"
NOW = datetime.now(UTC)


def offered() -> list:
    start = NOW + timedelta(hours=2)

    def quote(game_id: int, outcome: str, odds: int) -> Quote:
        away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
        event = Event("nhl", str(game_id), away, home, start, game_id)
        return Quote(event, Price(event.event_id, MONEYLINE, outcome, None, odds, "dk"), NOW)

    return offers(
        [quote(A, "BOS", 2300), quote(A, "TOR", 1666), quote(B, "COL", 1800), quote(B, "MIN", 2050)]
    )


def state(*legs: str, stake: int | None = 10, version: int = 1) -> dict[str, Any]:
    """The link's state with this draft (api.state_json's shape)."""
    draft = Draft(legs, stake)
    priced = tree.price_draft(draft, offered(), now=NOW, same_game_factor_milli=850, max_payout=0)
    return {
        "member": {"name": "Ana", "cash": 1000},
        "version": version,
        "limits": {"max_legs": 10, "max_stake": 0},
        "problem": None,
        "draft": api.draft_json(draft),
        "slip": api.slip_json(draft, priced),
        "bet": None,
    }


def placed_state() -> dict[str, Any]:
    bet = {
        "id": 7,
        "kind": "Game bet",
        "stake": 10,
        "odds_milli": 1666,
        "odds_text": "-150 (1.666)",
        "same_game_factor": None,
        "status": "open",
        "payout_if_won": 16,
        "payout": None,
        "result": "Open: pays 16 points if it wins",
        "placed_at": NOW.isoformat(),
        "settled_at": None,
        "legs": [
            {
                "no": 1,
                "game_id": A,
                "title": "BOS @ TOR: TOR moneyline",
                "start": NOW.isoformat(),
                "odds_milli": 1666,
                "odds_text": "-150 (1.666)",
                "status": "open",
            }
        ],
    }
    return {**state(), "draft": None, "slip": None, "bet": bet, "version": 2}


def games(*legs: str) -> dict[str, Any]:
    """GET games' answer for a slip of these legs."""
    found = [o for o in offered() if offer_key(o.game_id, o.selection) in legs]
    other, same = tree.adds(found, offered(), max_legs=10, props_offered=False)
    return {
        "version": 1,
        "adds": {"other_game": other, "same_game": same},
        "games": api.games_json(found, offered(), max_legs=10, props_offered=False),
        "problem": None,
    }


def run(first: dict[str, Any], steps: list[list[Any]], tmp_path: Path) -> dict[str, dict]:
    """The scenario's snapshots by label (see page_dom.mjs)."""
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"state": first, "steps": steps}))
    done = subprocess.run(
        [NODE or "node", str(HARNESS), str(STATIC_DIR / "page.js"), str(scenario)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return {snap["label"]: snap for snap in json.loads(done.stdout)}


def test_place_waits_for_a_leg_just_added_to_be_priced(tmp_path):
    snaps = run(
        state(TOR_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML)],
            ["snap", "ready"],
            ["click", "add"],
            ["choose", "add-game", str(B)],
            ["choose", "add-type", MONEYLINE],
            ["choose", "add-bet", COL_ML],
            ["click", "add-confirm"],
            ["snap", "saving"],
            ["respond", "PUT draft", 200, state(TOR_ML, COL_ML, version=2)],
            ["snap", "saved"],
        ],
        tmp_path,
    )
    assert snaps["ready"]["ids"]["place"]["disabled"] is False
    saving = snaps["saving"]
    assert saving["requests"] == ["PUT draft"]
    assert saving["ids"]["place"]["disabled"] is True  # not "Your slip changed" on a click
    assert saving["ids"]["place-note"]["text"] == "Updating…"
    saved = snaps["saved"]["ids"]
    assert saved["place"] == {"text": "Place 2-leg parlay", "disabled": False, "hidden": False}
    assert saved["place-note"]["text"] == ""


@pytest.mark.parametrize(
    ("action", "request_name"),
    [(["click", "place"], "POST place"), (["choose", "audience-public", "public"], "PUT draft")],
)
def test_a_slip_placed_elsewhere_says_so_on_the_bet(tmp_path, action, request_name):
    snaps = run(
        state(TOR_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML)],
            action,
            ["respond", request_name, 409, {"error": api.ALREADY_PLACED, "state": placed_state()}],
            ["snap", "placed"],
        ],
        tmp_path,
    )
    placed = snaps["placed"]
    assert placed["ids"]["legs-title"]["text"] == "Legs" and "place" not in placed["ids"]
    assert placed["banner"] == api.ALREADY_PLACED


def test_the_game_menu_takes_the_focus_once_the_games_load(tmp_path):
    snaps = run(
        state(version=0, stake=None),  # an empty slip opens a new leg at once
        [
            ["snap", "loading"],
            ["respond", "GET games", 200, games()],
            ["snap", "loaded"],
        ],
        tmp_path,
    )
    loading = snaps["loading"]
    assert loading["ids"]["add-game"]["disabled"] is True and loading["active"] == "body"
    loaded = snaps["loaded"]
    assert loaded["ids"]["add-game"]["disabled"] is False and loaded["active"] == "add-game"


def test_the_focus_stays_where_the_member_put_it_when_the_games_load(tmp_path):
    snaps = run(
        state(version=0, stake=None),
        [["type", "stake", "25"], ["respond", "GET games", 200, games()], ["snap", "loaded"]],
        tmp_path,
    )
    assert snaps["loaded"]["active"] == "stake"
