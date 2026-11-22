from dataclasses import replace

import pytest

from vezina.games import events
from vezina.games.events import (
    CatchingUp,
    GameEnd,
    Goal,
    PeriodEnd,
    PowerPlay,
    classify,
    latest_gif,
    new_plays,
    plan,
)
from vezina.nhl.models import Play, PlayByPlay


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


def all_events(pbp, plays=None):
    plays = pbp.plays if plays is None else plays
    return [e for p in plays if (e := classify(p, pbp)) is not None]


def of(kind, evs):
    return [e for e in evs if isinstance(e, kind)]


def test_event_keys():
    assert events.EVENT_KEYS == ("goal", "powerplay", "period_start", "period_end", "win")
    keys = {Goal.key, PowerPlay.key, events.PeriodStart.key, PeriodEnd.key, GameEnd.key}
    assert keys == set(events.EVENT_KEYS)
    assert events.GIF_EVENT_KEYS == ("goal", "powerplay", "win")


def test_goals(pbp):
    goals = of(Goal, all_events(pbp))
    assert len(goals) == 11
    assert [g.team for g in goals] == [
        "EDM", "EDM", "CAR", "EDM", "CAR", "CAR", "CAR", "EDM", "CAR", "CAR", "CAR",
    ]  # fmt: skip
    first = goals[0]
    assert first.scorer == "Owen Michaels"
    assert first.assists == ("Ryan Shea", "Devon Levi")
    assert str(first.score) == "EDM 1 - 0 CAR"
    assert (first.period, first.time, first.strength) == (1, "10:38", "EV")
    assert [g.strength for g in goals] == [
        "EV", "PP", "EV", "SH", "EV", "EV", "PP", "PP", "PP", "EV", "PP",
    ]  # fmt: skip
    assert goals[-1].scorer == "Alexander Nikishin"
    assert str(goals[-1].score) == "EDM 4 - 7 CAR"


def test_powerplays_skip_coincidental(pbp):
    pps = of(PowerPlay, all_events(pbp))
    assert len(pps) == 11  # 13 penalties, one coincidental pair at 13:46 of the 2nd
    assert all(p.time != "13:46" for p in pps)
    first = pps[0]
    assert (first.team, first.penalized_team, first.penalty, first.minutes) == (
        "EDM", "CAR", "Hooking", 2,
    )  # fmt: skip
    assert first.player == "Andrei Svechnikov"


def test_powerplay_rules(pbp):
    team = pbp.home.id

    def penalty(order, code="MIN", duration=2, team_id=team):
        details = {"typeCode": code, "duration": duration, "descKey": "high-sticking"}
        return Play(order, "penalty", 1, "05:00", team_id, details)

    def with_plays(*plays):
        return replace(pbp, plays=plays)

    misconduct = penalty(1, code="MIS", duration=10)
    assert classify(misconduct, with_plays(misconduct)) is None
    # 2+2 against 2 at the same time: one power play, reported on the first penalty only.
    a, b, c = penalty(1), penalty(2), penalty(3, team_id=pbp.away.id)
    game = with_plays(a, b, c)
    pp = classify(a, game)
    assert isinstance(pp, PowerPlay)
    assert pp.team == pbp.away.abbrev
    assert pp.penalty == "High sticking"
    assert classify(b, game) is None
    assert classify(c, game) is None


def test_period_and_game_end(pbp):
    evs = all_events(pbp)
    ends = of(PeriodEnd, evs)
    assert [(e.period, str(e.score)) for e in ends] == [
        (1, "EDM 2 - 0 CAR"), (2, "EDM 4 - 5 CAR"), (3, "EDM 4 - 7 CAR"),
    ]  # fmt: skip
    assert ends[0].team == "EDM"
    (game_end,) = of(GameEnd, evs)
    assert (game_end.winner, game_end.decided_in, game_end.team) == ("CAR", "REG", "CAR")
    starts = of(events.PeriodStart, evs)
    assert [(e.period, str(e.score)) for e in starts] == [
        (1, "EDM 0 - 0 CAR"), (2, "EDM 2 - 0 CAR"), (3, "EDM 4 - 5 CAR"),
    ]  # fmt: skip
    assert len(evs) == 11 + 11 + 3 + 3 + 1


def test_ignores_other_plays(pbp):
    assert all(classify(p, pbp) is None for p in pbp.plays if p.type in {"faceoff", "hit"})


def test_shootout_goal_ignored(pbp):
    play = Play(9999, "goal", 5, "00:00", pbp.home.id, {}, period_type="SO")
    assert classify(play, pbp) is None


def test_incremental_replay_has_no_duplicates(pbp):
    whole = all_events(pbp)
    for split in (0, 263, 500, 839):
        early = replace(pbp, plays=tuple(p for p in pbp.plays if p.sort_order <= split))
        first = all_events(early, new_plays(early, -1))
        second = all_events(pbp, new_plays(pbp, split))
        assert first + second == whole


def test_plan_small_backlog(pbp):
    p = plan(pbp, 700)
    assert p.catch_up is None
    assert p.through == pbp.plays[-1].sort_order
    assert p.events == tuple(all_events(pbp, new_plays(pbp, 700)))
    assert len(p.events) <= events.MAX_EVENTS_PER_TICK


def test_plan_nothing_new(pbp):
    last = pbp.plays[-1].sort_order
    assert plan(pbp, last) == events.Plan(None, (), last)


def test_plan_catch_up_keeps_goals_and_result(pbp):
    p = plan(pbp, -1)
    assert isinstance(p.catch_up, CatchingUp)
    assert len(of(Goal, p.events)) == 11
    assert len(of(GameEnd, p.events)) == 1
    assert len(p.events) == 12
    assert p.catch_up.skipped == 17
    assert str(p.catch_up.score) == "EDM 4 - 7 CAR"


async def test_latest_gif(db):
    from pathlib import Path

    default = events.DEFAULT_GIFS["goal"]
    assert Path(default).is_file() and Path(default).read_bytes()[:6] == b"GIF89a"
    assert await latest_gif(db, "CAR", "goal", "ph") == default
    assert await latest_gif(db, None, "goal", "ph") == default
    assert await latest_gif(db, None, "win", "ph") == "ph"
    await db.execute("INSERT INTO team_gifs VALUES ('CAR', 'goal', 'https://gif/car')")
    assert await latest_gif(db, "CAR", "goal", "ph") == "https://gif/car"
    assert await latest_gif(db, "CAR", "win", "ph") == "ph"


def test_tracked_fingerprints_and_signatures(pbp):
    from vezina.games.events import Goal, PowerPlay, tracked

    events = tracked(pbp, pbp.plays[-1].sort_order)
    assert tracked(pbp) == events  # no cursor: the whole feed
    goals = [e for e in events if isinstance(e, Goal)]
    pps = [e for e in events if isinstance(e, PowerPlay)]
    assert len(goals) == 11 and pps
    assert len({e.fingerprint for e in events}) == len(events)  # unique per game
    assert tracked(pbp, goals[0].sort_order)[-1] == goals[0]
    g = goals[0]
    assert g.fingerprint == f"goal:{g.period}:{g.score.away_goals}-{g.score.home_goals}"
    assert g.fingerprint == replace(g, time="00:01", sort_order=1).fingerprint
    assert g.signature != replace(g, assists=()).signature
    assert g.signature != replace(g, time="00:01").signature
    pp = pps[0]
    assert pp.fingerprint == f"pp:{pp.period}:{pp.penalized_team}:{pp.time}"
    assert pp.signature != replace(pp, penalty="Minor").signature


def test_generic_penalty_is_not_detailed(pbp):
    from vezina.games.events import PowerPlay, tracked

    pp = next(e for e in tracked(pbp, 10**6) if isinstance(e, PowerPlay))
    assert pp.detailed
    assert not replace(pp, penalty="Minor").detailed
    assert not replace(pp, penalty="Bench minor").detailed


def test_plan_ignores_republished_plays_for_catch_up(pbp):
    """A bulk republish mid-game: everything already posted comes back with new
    sort orders. Only genuinely new events count towards the catch-up limit."""
    from vezina.games.events import classify

    events = [e for p in pbp.plays if (e := classify(p, pbp)) is not None]
    posted = {e.fingerprint for e in events if hasattr(e, "fingerprint")}
    p = plan(pbp, -1, posted)
    assert p.catch_up is None
    assert len(p.events) == len(events)  # all kept, so the poster can edit/skip them
