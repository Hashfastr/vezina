import pytest

from vezina.nhl.teams import TEAMS, team
from vezina.roles.selector import (
    MAX_REACTIONS,
    SelectionChange,
    format_ref,
    get_user_team,
    message_for_team,
    parse_ref,
    resolve_selection,
    selector_messages,
    selector_refs,
    set_user_team,
)


def test_selector_messages_split_by_conference():
    east, west = selector_messages()
    assert (east.key, west.key) == ("east", "west")
    assert (east.kv_key, west.kv_key) == ("team_select:east", "team_select:west")
    assert east.title == "Eastern Conference"
    for msg in (east, west):
        assert len(msg.teams) == 16 <= MAX_REACTIONS
        assert len({t.emoji_name for t in msg.teams}) == 16
    assert set(east.teams) | set(west.teams) == set(TEAMS)
    assert [d for d, _ in east.divisions] == ["Atlantic", "Metropolitan"]
    assert [d for d, _ in west.divisions] == ["Central", "Pacific"]


def test_description_groups_by_division():
    east, _ = selector_messages()
    text = east.description(lambda t: f"[{t.abbrev}]")
    assert "**Atlantic**\n[BOS] Boston Bruins" in text
    assert "**Metropolitan**" in text
    assert text.index("Atlantic") < text.index("Metropolitan")
    assert "Edmonton" not in text


def test_message_for_team():
    assert message_for_team(team("TOR")).key == "east"
    assert message_for_team(team("EDM")).key == "west"


TOR, EDM = team("TOR"), team("EDM")


@pytest.mark.parametrize(
    ("current", "reacted", "added", "expected"),
    [
        (None, TOR, True, SelectionChange(add=TOR, remove=None, team="TOR")),  # first pick
        ("EDM", TOR, True, SelectionChange(add=TOR, remove=EDM, team="TOR")),  # switch
        ("TOR", TOR, True, SelectionChange(add=TOR, remove=None, team="TOR")),  # re-pick
        ("TOR", TOR, False, SelectionChange(add=None, remove=TOR, team=None)),  # unreact current
        ("TOR", EDM, False, SelectionChange(add=None, remove=None, team="TOR")),  # unreact other
        (None, EDM, False, SelectionChange(add=None, remove=None, team=None)),
    ],
)
def test_resolve_selection(current, reacted, added, expected):
    assert resolve_selection(current, reacted, added) == expected


def test_refs_roundtrip():
    assert parse_ref(format_ref(1, 2)) == (1, 2)
    assert parse_ref(None) is None
    assert parse_ref("garbage") is None
    assert parse_ref("1:x") is None


async def test_selector_refs(db):
    assert await selector_refs(db) == {}
    await db.kv_set("team_select:west", "10:99")
    refs = await selector_refs(db)
    assert list(refs) == [99] and refs[99].key == "west"


async def test_user_team_upsert(db):
    assert await get_user_team(db, 1) is None
    await set_user_team(db, 1, "TOR")
    assert await get_user_team(db, 1) == "TOR"
    await db.execute("UPDATE user_profile SET is_minor = 0 WHERE user_id = 1")
    await set_user_team(db, 1, None)
    assert await get_user_team(db, 1) is None
    row = await db.fetchone("SELECT is_minor FROM user_profile WHERE user_id = 1")
    assert row["is_minor"] == 0


async def test_team_since_restarts_only_on_a_change(db):
    from vezina.roles.selector import set_user_team

    async def since():
        row = await db.fetchone("SELECT team_since FROM user_profile WHERE user_id = 1")
        return row["team_since"]

    await set_user_team(db, 1, "TOR")
    first = await since()
    await set_user_team(db, 1, "TOR")
    assert await since() == first
    await db.execute("UPDATE user_profile SET team_since = 'old' WHERE user_id = 1")
    await set_user_team(db, 1, "EDM")
    assert await since() not in ("old", None)
