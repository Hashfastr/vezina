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
    last_minute = intermission.status_text(2, ends, ends - timedelta(seconds=1))
    assert last_minute is not None and last_minute.endswith("1 min left")
    assert intermission.status_text(1, ends, ends) is None


async def test_start_active_clear(db):
    await store.upsert(db, ScheduledGame(1, "EDM", "CAR", T, "LIVE"))
    await store.update(db, 1, voice_channel_id=77)
    assert await intermission.active(db) == []
    await intermission.start(db, 1, 2, T)
    assert await intermission.active(db) == [intermission.Countdown(1, 77, 2, T)]
    await intermission.clear(db, 1)
    assert await intermission.active(db) == []


def test_countdown_end_follows_the_nhl_intermission_clock(nhl_fixture):
    import dataclasses
    from datetime import UTC, datetime

    from vezina.nhl.models import GameClock, PlayByPlay

    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    now = datetime(2026, 11, 22, tzinfo=UTC)

    def clock(period, remaining, in_intermission=True, kind="REG"):
        c = GameClock(period, kind, remaining, False, in_intermission)
        return dataclasses.replace(pbp, clock=c)

    assert intermission.ends_from_clock(clock(1, "17:30"), now) == now + timedelta(
        minutes=17, seconds=30
    )
    assert intermission.ends_from_clock(clock(1, "17:30", in_intermission=False), now) is None
    assert intermission.ends_from_clock(clock(3, "10:00"), now) is None  # no countdown after 3rd
    assert intermission.ends_from_clock(clock(1, "--"), now) is None
