import json
from dataclasses import replace
from pathlib import Path

from vezina.contracts.capwages import parse_player
from vezina.contracts.players import Player
from vezina.contracts.view import contract_embed, did_you_mean, not_found, year_table
from vezina.nhl.teams import BY_ABBREV

FIXTURES = Path(__file__).parent.parent / "fixtures" / "capwages"


def load(name):
    found = parse_player(json.loads((FIXTURES / f"{name}.json").read_text()))
    assert found is not None
    return found


def test_current_contract():
    embed = contract_embed(load("quinn-hughes"), "2026-27")
    assert embed.title == "Quinn Hughes"
    assert embed.url == "https://capwages.com/players/quinn-hughes"
    assert embed.colour is not None and embed.colour.value == BY_ABBREV["MIN"].color
    text = embed.description or ""
    assert "Minnesota Wild · LD" in text
    assert "**Cap hit $7,850,000** (9.63% of the cap) · 6 years, $47,100,000 total" in text
    assert "Standard Contract signed Oct. 1, 2021 with Vancouver Canucks" in text
    assert "Runs 2021-22 to 2026-27 (1 season left, this one included), then **UFA**" in text
    table = embed.fields[0].value or ""
    assert "▸ 2026-27   $7.85M   $8.25M" in table
    assert embed.thumbnail.url and embed.footer.text and "CapWages" in embed.footer.text


def test_extension_shown_beside_the_current_deal():
    embed = contract_embed(load("connor-mcdavid"), "2025-26")
    assert "Runs 2018-19 to 2025-26 (1 season left" in (embed.description or "")
    names = [f.name for f in embed.fields]
    assert names[1] == "Signed: Standard Contract (Extension), from 2026-27"
    assert "Clauses: NMC (Full No-Move Clause.)" in (embed.fields[1].value or "")


def test_no_contract_this_season():
    embed = contract_embed(load("quinn-hughes"), "2028-29")
    text = embed.description or ""
    assert "No contract for 2028-29. Last deal ended in 2026-27 (**UFA**)" in text
    assert not embed.fields


def test_no_contracts_at_all():
    found = replace(load("quinn-hughes"), contracts=(), team="", team_name="", status="AHL")
    embed = contract_embed(found, "2026-27")
    text = embed.description or ""
    assert text.startswith("AHL") and "CapWages lists no contract for Quinn Hughes." in text


def test_table_fits_a_field():
    contract = load("quinn-hughes").contracts[0]
    assert len(year_table(contract, "2026-27")) <= 1024


def test_messages():
    players = [
        Player(1, "Quinn", "Hughes", "MIN", "D", 43),
        Player(2, "Jack", "Hughes", "NJD", "C", 86),
    ]
    text = did_you_mean("hughes", players)
    assert "• Quinn Hughes · MIN · D #43" in text and "• Jack Hughes · NJD · C #86" in text
    assert "**nobody\\_here**" in not_found("nobody_here")
