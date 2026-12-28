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

from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.parlays import tree, view
from vezina.parlays.draft import Draft
from vezina.parlays.offers import offer_key, offers, prop_offers
from vezina.parlays.rules import MONEYLINE, OVER
from vezina.web import api, shell
from vezina.web.app import STATIC_DIR

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = Path(__file__).parent / "page_dom.mjs"
A, B = 2026020500, 2026020501  # BOS @ TOR, COL @ MIN
TOR_ML = f"{A}:ml:TOR:"
COL_ML = f"{B}:ml:COL:"
MATTHEWS, MARCHAND = 8479318, 8473419  # TOR, BOS
MATTHEWS_POINTS = f"{A}:pts:{MATTHEWS}:over:1.5"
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
        "result": "Open - Pays 16 points",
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


def games(*legs: str, props_offered: bool = False) -> dict[str, Any]:
    """GET games' answer for a slip of these legs."""
    found = [o for o in offered() if offer_key(o.game_id, o.selection) in legs]
    other, same = tree.adds(found, offered(), max_legs=10, props_offered=props_offered)
    return {
        "version": 1,
        "adds": {"other_game": other, "same_game": same},
        "games": api.games_json(found, offered(), max_legs=10, props_offered=props_offered),
        "problem": None,
    }


def props() -> dict[str, Any]:
    """GET games/A/props' answer: a points prop for a player of each team."""
    event = Event("nhl", str(A), "BOS", "TOR", NOW + timedelta(hours=2), A)

    def points(player_id: int, name: str) -> PropQuote:
        price = PropPrice(event.event_id, "points", player_id, name, OVER, 1.5, 2050, "dk")
        return PropQuote(event, price, NOW)

    found = prop_offers([points(MATTHEWS, "Auston Matthews"), points(MARCHAND, "Brad Marchand")])
    teams = {MATTHEWS: "TOR", MARCHAND: "BOS"}
    return {"game_id": A, "props": api.props_json(A, found, teams), "problem": None}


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
    [(["click", "place"], "POST place"), (["check", "post-public", True], "PUT draft")],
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
    assert placed["controls"] == []  # a placed bet's page is a report: nothing to click or edit


def test_a_placed_bets_link_is_a_report_with_nothing_to_edit(tmp_path):
    """Once placed, the link shows the bet: no stake, menus, buttons or links."""
    snaps = run(placed_state(), [["snap", "placed"]], tmp_path)
    placed = snaps["placed"]
    assert placed["controls"] == [] and placed["requests"] == []
    assert placed["ids"]["legs-title"]["text"] == "Legs"


def test_a_placed_same_game_parlay_shows_its_note_as_discord_does(tmp_path):
    """vezina-8qh: the note under a placed same game parlay, view.same_game_note's words."""
    first = placed_state()
    first["bet"] = {**first["bet"], "kind": "Same game parlay", "same_game_factor": "0.85"}
    page = run(first, [["snap", "placed"]], tmp_path)["placed"]["ids"]["page"]["text"]
    assert view.same_game_note(850) in page
    assert "for each leg after the first" not in page


def test_the_post_checkbox_is_the_drafts_public_flag(tmp_path):
    snaps = run(
        state(TOR_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML)],
            ["snap", "private"],
            ["check", "post-public", True],
            ["snap", "saving"],
            [
                "respond",
                "PUT draft",
                200,
                {
                    **state(TOR_ML, version=2),
                    "draft": {"legs": [TOR_ML], "stake": 10, "public": True},
                },
            ],
            ["snap", "public"],
        ],
        tmp_path,
    )
    private = snaps["private"]
    assert private["ids"]["post-public"]["checked"] is False
    assert private["labels"]["post-public"] == "Post in #the-books"
    assert snaps["saving"]["requests"] == ["PUT draft"]
    assert snaps["public"]["ids"]["post-public"]["checked"] is True


def test_the_page_drops_the_texts_members_dont_need(tmp_path):
    """vezina-8jl: no audience wording, no bet type descriptions, no "Add a
    leg first" on an empty slip (Place is disabled, its note empty)."""
    snaps = run(
        state(version=0, stake=None),
        [
            ["respond", "GET games", 200, games()],
            ["choose", "add-game", str(A)],
            ["choose", "add-type", MONEYLINE],
            ["snap", "empty"],
        ],
        tmp_path,
    )
    empty = snaps["empty"]
    assert empty["ids"]["place"]["disabled"] is True
    assert empty["ids"]["place-note"]["text"] == ""
    assert "add-type-hint" not in empty["ids"]
    page = empty["ids"]["page"]["text"]
    for gone in ("Add a leg first", "Who sees the bet", "Everyone", "mentioning no one"):
        assert gone not in page
    assert "Who wins" not in page  # no bet type descriptions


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


# ---- vezina-kv6: the add-leg menu, Player bets, team radios, trimmed texts ---------------


def game_options(snap: dict) -> list[list[str]]:
    return snap["selects"]["add-game"][1:]  # past "Pick a game"


def test_add_leg_offers_player_bets_on_the_slips_game_then_other_games(tmp_path):
    snaps = run(
        state(TOR_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML, props_offered=True)],
            ["click", "add"],
            ["snap", "menu"],
        ],
        tmp_path,
    )
    menu = snaps["menu"]
    game_b = next(g for g in games()["games"] if g["id"] == B)
    separator = ["", "────────"]  # disabled: it can't be picked
    assert game_options(menu) == [["props", "Player bets"], separator, [str(B), game_b["title"]]]
    assert menu["active"] == "add-game"
    page = menu["ids"]["page"]["text"]
    for gone in ("More bets on", "Another game", "makes it a", "Add leg:"):
        assert gone not in page


def test_add_leg_has_no_player_bets_without_player_props(tmp_path):
    snaps = run(
        state(TOR_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML, props_offered=False)],
            ["click", "add"],
            ["snap", "menu"],
        ],
        tmp_path,
    )
    assert [value for value, _ in game_options(snaps["menu"])] == [str(B)]
    assert "Player bets" not in snaps["menu"]["ids"]["page"]["text"]


def test_a_parlay_offers_no_player_bets_on_its_games(tmp_path):
    """Both games are on the slip: Add leg has nothing to offer (the same game
    branch is closed to a parlay, so no Player bets either)."""
    snaps = run(
        state(TOR_ML, COL_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML, COL_ML, props_offered=True)],
            ["snap", "full"],
        ],
        tmp_path,
    )
    full = snaps["full"]["ids"]
    assert full["add"]["disabled"] is True
    assert full["add-note"]["text"] == "No other game has odds right now."


def test_player_bets_go_team_player_bet_without_a_bet_type_menu(tmp_path):
    snaps = run(
        state(TOR_ML),
        [
            ["respond", "GET games", 200, games(TOR_ML, props_offered=True)],
            ["click", "add"],
            ["choose", "add-game", "props"],
            ["snap", "loading"],
            ["respond", f"GET games/{A}/props", 200, props()],
            ["snap", "teams"],
            ["check", "add-team-TOR", True],
            ["snap", "team"],
            ["choose", "add-player", str(MATTHEWS)],
            ["choose", "add-bet", MATTHEWS_POINTS],
            ["click", "add-confirm"],
            ["snap", "added"],
        ],
        tmp_path,
    )
    loading = snaps["loading"]
    assert "add-type" not in loading["ids"]  # Player bets is the only bet type
    assert loading["selects"]["add-game"][0][0] == "" and loading["active"] == "add-game"
    assert loading["ids"]["add-team"]["text"] == "TeamLoading player bets…"
    teams = snaps["teams"]
    assert "add-type" not in teams["ids"] and "add-team" not in teams["selects"]
    assert teams["labels"]["add-team-BOS"] == "BOS"
    assert teams["labels"]["add-team-TOR"] == "TOR"  # abbreviations only, side by side
    assert not teams["ids"]["add-team-BOS"]["checked"] and "add-player" not in teams["ids"]
    team = snaps["team"]
    assert team["ids"]["add-team-TOR"]["checked"] and team["active"] == "add-team-TOR"
    assert [name for _, name in team["selects"]["add-player"][1:]] == ["Auston Matthews"]
    added = snaps["added"]
    assert added["requests"] == ["PUT draft"]
    # the same game parlay's new leg, waiting for its price
    assert "2BOS @ TORAuston Matthews Over 1.5 pointsOdds …" in added["ids"]["page"]["text"]


def test_player_bets_as_the_bet_type_turn_into_team_radios_and_back(tmp_path):
    snaps = run(
        state(version=0, stake=None),  # an empty slip: game, then bet type
        [
            ["respond", "GET games", 200, games(props_offered=True)],
            ["choose", "add-game", str(A)],
            ["snap", "types"],
            ["choose", "add-type", "props"],
            ["respond", f"GET games/{A}/props", 200, props()],
            ["snap", "teams"],
            ["click", "add-type-change"],
            ["snap", "back"],
        ],
        tmp_path,
    )
    types = snaps["types"]["selects"]["add-type"]
    assert ["props", "Player bets"] in types
    teams = snaps["teams"]
    assert "add-type" not in teams["ids"]  # the menu is gone ...
    assert teams["active"] == "add-type-change"  # ... the way back has the focus
    assert teams["ids"]["add-type-change"]["text"] == "Change"
    assert {"add-team-BOS", "add-team-TOR"} <= set(teams["ids"])
    back = snaps["back"]
    assert back["active"] == "add-type" and "add-team" not in back["ids"]
    assert back["ids"]["add-type"]["disabled"] is False


def test_the_kind_heads_the_legs_and_the_texts_are_trimmed(tmp_path):
    snaps = run(
        state(TOR_ML),
        [["respond", "GET games", 200, games(TOR_ML)], ["snap", "one leg"]],
        tmp_path,
    )
    one = snaps["one leg"]
    assert one["title"] == "Hock(b)et(ting)" == shell.TITLE
    assert one["ids"]["legs-title"]["text"] == "Game bet"
    page = one["ids"]["page"]["text"]
    assert page.startswith("Hock(b)et(ting)Ana · 1,000 points")
    assert page.count("Game bet") == 1  # the kind is no longer at the top too
    assert "Total Payment16 points" in page
    gone = ("Your bet slip", "Refresh odds", "Odds from", "You have", "Pays if it wins", "Add leg:")
    for text in gone:
        assert text not in page
    assert one["ids"]["stake-note"]["text"] == ""  # the cash is on the line above


def test_the_legs_heading_says_legs_on_an_empty_slip(tmp_path):
    snaps = run(
        state(version=0, stake=None),
        [["respond", "GET games", 200, games()], ["click", "add-cancel"], ["snap", "empty"]],
        tmp_path,
    )
    empty = snaps["empty"]["ids"]
    assert empty["legs-title"]["text"] == "Legs"
    assert "No legs yet: add one to start." in empty["page"]["text"]
