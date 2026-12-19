import json
from datetime import date
from pathlib import Path

import pytest

from vezina.contracts.capwages import (
    current_season,
    full_money,
    money,
    parse_player,
    short_money,
    slug_bases,
    slugify,
    suffixed,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "capwages"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("Quinn Hughes", "quinn-hughes"),
        ("J.T. Miller", "j-t-miller"),
        ("Ryan O'Reilly", "ryan-o-reilly"),
        ("Tim Stützle", "tim-stutzle"),
        ("Oliver Ekman-Larsson", "oliver-ekman-larsson"),
        ("Jack St. Ivany", "jack-st-ivany"),
    ],
)
def test_slugify(name, slug):
    assert slugify(name) == slug


def test_slug_candidates():
    assert slug_bases(["Zachary", "zach", "Zachary"], "Bolduc") == ["zachary-bolduc", "zach-bolduc"]
    assert suffixed("sebastian-aho") == [
        "sebastian-aho",
        "sebastian-aho-1",
        "sebastian-aho-2",
        "sebastian-aho-3",
    ]


@pytest.mark.parametrize(
    ("day", "season"),
    [
        (date(2026, 12, 14), "2026-27"),
        (date(2027, 6, 30), "2026-27"),
        (date(2027, 7, 1), "2027-28"),
        (date(2099, 8, 1), "2099-00"),
    ],
)
def test_current_season(day, season):
    assert current_season(day) == season


def test_money():
    assert money("$7,850,000") == 7_850_000
    assert money("") is None and money(None) is None and money("n/a") is None
    assert money(5) == 5
    assert short_money(7_850_000) == "$7.85M"
    assert short_money(12_500_000) == "$12.5M"
    assert short_money(17_000_000) == "$17M"
    assert short_money(15_925_000) == "$15.93M"
    assert short_money(916_667) == "$917K"
    assert short_money(0) == "-" and short_money(None) == "-"
    assert full_money(7_850_000) == "$7,850,000" and full_money(None) == "-"


def test_parse_player():
    found = parse_player(fixture("quinn-hughes"))
    assert found is not None
    assert (found.name, found.slug, found.nhl_id, found.team) == (
        "Quinn Hughes",
        "quinn-hughes",
        8480800,
        "MIN",
    )
    assert found.url == "https://capwages.com/players/quinn-hughes"
    newest, elc = found.contracts
    assert newest.kind == "Standard Contract" and newest.value == 47_100_000
    assert (newest.first_season, newest.last_season) == ("2021-22", "2026-27")
    assert newest.cap_hit("2026-27") == 7_850_000
    last_year = newest.year("2026-27")
    assert last_year is not None and last_year.base_salary == 8_250_000
    assert elc.kind == "Entry-Level Contract" and elc.expiry_status == "10.2(c)"


def test_current_upcoming_latest():
    found = parse_player(fixture("connor-mcdavid"))
    assert found is not None
    old, extension, latest = found.current("2025-26"), found.current("2026-27"), found.latest()
    assert old is not None and extension is not None and latest is not None
    # 2025-26: the old deal runs, the extension is signed
    assert old.last_season == "2025-26"
    assert [c.first_season for c in found.upcoming("2025-26")] == ["2026-27"]
    assert extension.kind == "Standard Contract (Extension)"
    assert extension.clauses() == ["NMC"]
    assert found.upcoming("2026-27") == []
    assert latest is extension and latest.last_season == "2027-28"
    assert found.current("2030-31") is None


def test_parse_player_tolerates_missing_fields():
    data = {
        "data": {
            "team": None,
            "player": {
                "name": "Solo",
                "slug": "solo",
                "nhlId": "x",
                "contracts": [{"details": [{"season": "2026-27"}, "junk"]}, "junk"],
            },
        }
    }
    found = parse_player(data)
    assert found is not None
    assert (found.name, found.nhl_id, found.team) == ("Solo", None, "")
    assert found.contracts[0].kind == "Contract"
    assert found.contracts[0].cap_hit() is None


@pytest.mark.parametrize(
    "data", [{}, {"data": None}, {"data": {"player": {}}}, {"error": "Player not found"}, []]
)
def test_parse_player_without_a_player(data):
    assert parse_player(data) is None
