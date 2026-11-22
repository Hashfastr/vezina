from datetime import UTC, datetime, timedelta

from vezina.games import intermission, store
from vezina.games.events import GameEnd, PeriodEnd, Score
from vezina.nhl.models import ScheduledGame

T = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)
SCORE = Score("EDM", "CAR", 1, 2)


def test_starts_intermission_only_after_1st_and_2nd():
    assert intermission.starts_intermission(PeriodEnd(1, 1, "REG", SCORE))
    assert intermission.starts_intermission(PeriodEnd(1, 2, "REG", SCORE))
    assert not intermission.starts_intermission(PeriodEnd(1, 3, "REG", SCORE))
    assert not intermission.starts_intermission(PeriodEnd(1, 4, "OT", SCORE))
    assert not intermission.starts_intermission(GameEnd(1, "CAR", SCORE, "REG"))


def test_status_text_counts_down_rounding_up():
    ends = T + intermission.LENGTH
    assert intermission.status_text(1, ends, T) == "⏱️ 1st intermission · 15 min left"
    assert intermission.status_text(2, ends, ends - timedelta(seconds=61)) == (
        "⏱️ 2nd intermission · 2 min left"
    )
    assert intermission.status_text(2, ends, ends - timedelta(seconds=1)).endswith("1 min left")
    assert intermission.status_text(1, ends, ends) is None


async def test_start_active_clear(db):
    await store.upsert(db, ScheduledGame(1, "EDM", "CAR", T, "LIVE"))
    await store.update(db, 1, voice_channel_id=77)
    assert await intermission.active(db) == []
    await intermission.start(db, 1, 2, T)
    assert await intermission.active(db) == [intermission.Countdown(1, 77, 2, T)]
    await intermission.clear(db, 1)
    assert await intermission.active(db) == []
