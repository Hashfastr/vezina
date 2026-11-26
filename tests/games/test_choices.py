from datetime import UTC, datetime, timedelta

from vezina.games import choices
from vezina.games.store import GameRow

NOW = datetime(2026, 11, 25, 17, tzinfo=UTC)


def game(gid, away, home, hours, state="scheduled"):
    return GameRow(gid, away, home, NOW + timedelta(hours=hours), state, None, None, None, -1, None)


def test_label_in_eastern_time():
    g = GameRow(
        1, "TOR", "MTL", datetime(2026, 11, 25, 0, tzinfo=UTC), "final", None, None, None, -1, None
    )
    assert choices.game_label(g) == "TOR @ MTL · Tue Nov 24 7:00 PM ET · final"


def test_matches_ids_abbreviations_and_team_names():
    g = game(2026020373, "TOR", "MTL", 0)
    for text in ("", "tor", "MTL", "leafs", "canadiens maple", "tor@mtl", "20260203"):
        assert choices.matches(g, text), text
    assert not choices.matches(g, "oilers")


def test_open_suggestions_closest_first_finished_newest_first():
    games = [game(1, "TOR", "MTL", -30), game(2, "EDM", "CGY", 2), game(3, "TOR", "BOS", 48)]
    assert [gid for _, gid in choices.game_choices(games, "", NOW, finished=False)] == [2, 1, 3]
    assert [gid for _, gid in choices.game_choices(games, "tor", NOW, finished=True)] == [3, 1]


def test_at_most_25():
    games = [game(i, "TOR", "MTL", i) for i in range(40)]
    assert len(choices.game_choices(games, "", NOW, finished=False)) == 25


async def insert(db, gid, hours, state):
    await db.execute(
        "INSERT INTO games (game_id, away, home, start_utc, state) VALUES (?, 'TOR', 'MTL', ?, ?)",
        (gid, (NOW + timedelta(hours=hours)).isoformat(), state),
    )


async def test_suggest_games_picks_states_and_windows(db):
    await insert(db, 1, 5, "scheduled")
    await insert(db, 2, -48, "archived")  # reopenable, and replayable
    await insert(db, 3, -24, "final")
    await insert(db, 4, -1, "live")  # neither
    await insert(db, 5, 24 * 20, "scheduled")  # beyond the open window
    await insert(db, 6, -24 * 100, "final")  # beyond the replay window
    opened = await choices.suggest_games(db, "", NOW, finished=False)
    replay = await choices.suggest_games(db, "", NOW, finished=True)
    assert [gid for _, gid in opened] == [1, 2]
    assert [gid for _, gid in replay] == [3, 2]
