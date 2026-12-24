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


def goals_upto(pbp, sort_order):
    """Fingerprints of the feed's goals up to `sort_order`: posted, as they are in
    a real game once the cursor has passed them (events.missed recovers the rest)."""
    return {e.fingerprint for e in events.tracked(pbp, sort_order) if isinstance(e, Goal)}


def test_event_keys():
    keys = {Goal.key, PowerPlay.key, events.PeriodStart.key, PeriodEnd.key, GameEnd.key}
    assert keys == {"goal", "powerplay", "period_start", "period_end", "win"}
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


@pytest.mark.parametrize(
    ("code", "away", "home"),
    [
        ("1551", "EV", "EV"),
        ("1541", "PP", "SH"),  # home penalty
        ("0651", "EV", "EV"),  # away goalie pulled for an extra attacker / empty net
        ("1560", "EV", "EV"),
        ("0541", "EV", "EV"),  # 4-on-4 plus an away extra attacker (COL@MIN 707)
        ("0641", "PP", "SH"),  # away power play with its goalie pulled
        ("0551", "SH", "PP"),  # away short-handed with its goalie pulled
        ("0101", "EV", "EV"),  # penalty shot
        ("", "EV", "EV"),
    ],
)
def test_strength_counts_goalies(pbp, code, away, home):
    """The NHL scores extra-attacker and empty-net goals at even strength."""
    goal = next(p for p in pbp.plays if p.type == "goal")
    as_away = replace(goal, situation_code=code, team_id=pbp.away.id)
    as_home = replace(goal, situation_code=code, team_id=pbp.home.id)
    assert (events.strength(as_away, pbp), events.strength(as_home, pbp)) == (away, home)


def test_shootout_fixture_extra_attacker_goals_are_even_strength(shootout_pbp):
    goals = of(Goal, all_events(shootout_pbp))
    assert [g.strength for g in goals[-3:]] == ["EV", "EV", "EV"]  # COL, goalie pulled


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
    p = plan(pbp, 700, goals_upto(pbp, 700))
    assert p.catch_up is None
    assert p.through == pbp.plays[-1].sort_order
    assert p.events == tuple(all_events(pbp, new_plays(pbp, 700)))
    assert len(p.events) <= events.MAX_EVENTS_PER_TICK


def test_plan_nothing_new(pbp):
    last = pbp.plays[-1].sort_order
    assert plan(pbp, last, {"game-end", *goals_upto(pbp, last)}) == events.Plan(None, (), last)


def _intermission(pbp, period):
    import dataclasses

    from vezina.nhl.models import GameClock

    clock = GameClock(period, "REG", "14:00", True, True)
    return dataclasses.replace(pbp, state="LIVE", clock=clock)


def _end_of(pbp, period):
    return next(p for p in pbp.plays if p.type == "period-end" and p.period == period)


def test_period_end_published_below_the_cursor_is_recovered(pbp):
    """The NHL inserted the period end under sort orders already seen (EDM@STL,
    vezina-efb.107): the cursor passed it, so it was never posted."""
    end = _end_of(pbp, 1)
    feed = _intermission(pbp, 1)
    cursor = end.sort_order + 3  # e.g. the next faceoff was published first
    p = plan(feed, cursor, {"start:1"})
    assert [e.fingerprint for e in p.events if isinstance(e, PeriodEnd)] == ["end:1"]
    again = plan(feed, cursor, {"start:1", "end:1"})  # once posted, done
    assert "end:1" not in [getattr(e, "fingerprint", None) for e in again.events]


def test_missed_only_recovers_what_is_current(pbp):
    feed = _intermission(pbp, 2)
    cursor = _end_of(pbp, 2).sort_order + 3
    goals = goals_upto(pbp, cursor)
    found = events.missed(feed, cursor, goals)
    assert [getattr(e, "fingerprint", None) for e in found] == ["end:2"]  # not end:1
    resumed = _playing(pbp, 3)
    assert events.missed(resumed, cursor, goals) == []  # play resumed: too late to announce


def test_goal_that_became_a_goal_below_the_cursor_is_recovered(pbp):
    """COL@NYR 2026020470 (vezina-n3j): the 3-3 goal was not a postable goal yet
    when the cursor passed its sort order, so it was never posted."""
    goal = of(Goal, all_events(pbp))[-1]
    cursor = goal.sort_order + 10
    others = goals_upto(pbp, cursor) - {goal.fingerprint}
    p = plan(pbp, cursor, others)
    assert [e for e in p.events if isinstance(e, Goal)] == [goal]
    assert of(Goal, plan(pbp, cursor, others | {goal.fingerprint}).events) == []  # once


def test_goal_published_twice_below_the_cursor_is_recovered_once(pbp):
    goal = next(p for p in pbp.plays if p.type == "goal")
    twice = replace(
        pbp,
        plays=tuple(
            sorted(
                (*pbp.plays, replace(goal, sort_order=goal.sort_order + 1)),
                key=lambda p: p.sort_order,
            )
        ),
    )
    found = events.missed(twice, goal.sort_order + 1, set())
    assert [getattr(e, "fingerprint", None) for e in found] == ["goal:1:1-0"]


def _playing(pbp, period):
    import dataclasses

    from vezina.nhl.models import GameClock

    clock = GameClock(period, "REG", "12:00", True, False)
    return dataclasses.replace(pbp, state="LIVE", clock=clock)


def test_game_end_below_the_cursor_is_recovered_once_final(pbp):
    last = pbp.plays[-1].sort_order
    goals = goals_upto(pbp, last)
    assert [type(e) for e in events.missed(pbp, last, goals)] == [events.GameEnd]
    assert events.missed(pbp, last, {"game-end", *goals}) == []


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

    # every GIF event ships its own built-in GIF, each a distinct real file
    assert set(events.DEFAULT_GIFS) == set(events.GIF_EVENT_KEYS)
    assert len({Path(p).read_bytes() for p in events.DEFAULT_GIFS.values()}) == 3
    for path in events.DEFAULT_GIFS.values():
        assert Path(path).is_file() and Path(path).read_bytes()[:6] == b"GIF89a"
        assert Path(path).stat().st_size < 8 * 1024 * 1024  # uploads on every post
    default, win = events.DEFAULT_GIFS["goal"], events.DEFAULT_GIFS["win"]
    assert await latest_gif(db, "CAR", "goal", "ph") == default
    assert await latest_gif(db, None, "goal", "ph") == default
    assert await latest_gif(db, None, "win", "ph") == win
    assert await latest_gif(db, None, "powerplay", "ph") == events.DEFAULT_GIFS["powerplay"]
    assert await latest_gif(db, None, "period_end", "ph") == "ph"  # no built-in
    await db.execute(
        "INSERT INTO team_gifs (team, event, url) VALUES ('CAR', 'goal', 'https://gif/car')"
    )
    assert await latest_gif(db, "CAR", "goal", "ph") == "https://gif/car"
    assert await latest_gif(db, "CAR", "win", "ph") == win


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


def test_tracked_keeps_the_last_copy_of_a_play_held_twice(pbp):
    """D2: the feed holds an old copy of a goal (no assists) and its republish
    (with them) at once: one event per fingerprint, the last published, as rekey."""
    import dataclasses

    from vezina.games.events import Goal, tracked

    goal = next(p for p in pbp.plays if p.type == "goal")
    unassisted = {**goal.details, "assist1PlayerId": None, "assist2PlayerId": None}
    old = dataclasses.replace(goal, sort_order=goal.sort_order - 1, details=unassisted)
    plays = tuple(sorted((*pbp.plays, old), key=lambda p: p.sort_order))
    events = tracked(dataclasses.replace(pbp, plays=plays))
    assert events == tracked(pbp)  # the republish (last) wins, in feed order
    copies = [e for e in events if isinstance(e, Goal) and e.sort_order <= goal.sort_order]
    assert copies[-1].sort_order == goal.sort_order and copies[-1].assists
    assert old.sort_order not in {e.sort_order for e in events}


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


# --- rekey: posts follow their goal / power play when its fingerprint changes ---


def _feed(pbp, *plays):
    return replace(pbp, state="LIVE", plays=tuple(plays))


def _players(pbp):
    ids = iter(pbp.players)
    return next(ids), next(ids)


def _goal(pbp, order, scorer, time, away, home):
    d = {"scoringPlayerId": scorer, "awayScore": away, "homeScore": home}
    return Play(order, "goal", 1, time, pbp.away.id, d)


def _signatures(pbp, feed):
    return {e.fingerprint: e.signature for e in events.tracked(feed)}


def test_rekey_renumbered_goal_after_overturn_follows_its_post(pbp):
    """Goal A (1-0) is overturned after goal B (2-0) posted and B is renumbered
    to 1-0: B's post moves to 1-0 and A's is displaced (overturned), instead of
    A's post being edited into B."""
    x, y = _players(pbp)
    a, b = _goal(pbp, 10, x, "05:00", 1, 0), _goal(pbp, 20, y, "10:00", 2, 0)
    posts = _signatures(pbp, _feed(pbp, a, b))
    renumbered = _feed(pbp, replace(b, sort_order=30, details={**b.details, "awayScore": 1}))
    change = events.rekey(renumbered, events.tracked(renumbered), posts)
    assert change.moves == {"goal:1:2-0": "goal:1:1-0"}
    assert change.displaced == ("goal:1:1-0",)


def test_rekey_same_scorer_hat_trick_uses_time(pbp):
    x, _ = _players(pbp)
    a, b = _goal(pbp, 10, x, "05:00", 1, 0), _goal(pbp, 20, x, "10:00", 2, 0)
    posts = _signatures(pbp, _feed(pbp, a, b))
    renumbered = _feed(pbp, replace(b, details={**b.details, "awayScore": 1}))
    change = events.rekey(renumbered, events.tracked(renumbered), posts)
    assert change.moves == {"goal:1:2-0": "goal:1:1-0"}
    assert change.displaced == ("goal:1:1-0",)


def test_rekey_renumbered_with_corrected_time_matches_by_scorer(pbp):
    x, y = _players(pbp)
    a, b = _goal(pbp, 10, x, "05:00", 1, 0), _goal(pbp, 20, y, "10:00", 2, 0)
    posts = _signatures(pbp, _feed(pbp, a, b))
    moved = replace(b, time_in_period="10:02", details={**b.details, "awayScore": 1})
    feed = _feed(pbp, moved)
    assert events.rekey(feed, events.tracked(feed), posts).moves == {"goal:1:2-0": "goal:1:1-0"}


def test_rekey_keeps_posts_for_ordinary_republishes(pbp):
    x, y = _players(pbp)
    a = _goal(pbp, 10, x, "05:00", 1, 0)
    posts = _signatures(pbp, _feed(pbp, a))
    for fixed in (  # corrected scorer, corrected time, new sort order
        replace(a, details={**a.details, "scoringPlayerId": y}),
        replace(a, time_in_period="05:03"),
        replace(a, sort_order=99, event_id=7),
    ):
        feed = _feed(pbp, fixed)
        assert events.rekey(feed, events.tracked(feed), posts) == events.Rekey()
    assert events.rekey(_feed(pbp), [], posts) == events.Rekey()  # gone: not a move


def _pen(pbp, order, team, time, player, desc="hooking"):
    d = {"typeCode": "MIN", "descKey": desc, "duration": 2, "committedByPlayerId": player}
    return Play(order, "penalty", 2, time, team, d)


def test_rekey_corrected_penalty_time_moves_the_power_play(pbp):
    x, y = _players(pbp)
    pen = _pen(pbp, 10, pbp.away.id, "10:36", x)
    posts = _signatures(pbp, _feed(pbp, pen))
    (old,) = posts
    feed = _feed(pbp, replace(pen, sort_order=12, time_in_period="10:38"))
    change = events.rekey(feed, events.tracked(feed), posts)
    assert change.moves == {old: old.replace("10:36", "10:38")}
    assert change.displaced == ()
    # another player's penalty, or the old penalty still there (offsetting): no move
    other = _feed(
        pbp, replace(pen, time_in_period="10:38", details={**pen.details, "committedByPlayerId": y})
    )
    assert events.rekey(other, events.tracked(other), posts).moves == {}
    partner = _pen(pbp, 11, pbp.home.id, "10:36", y)
    both = _feed(pbp, pen, partner, replace(pen, sort_order=12, time_in_period="12:00"))
    assert events.rekey(both, events.tracked(both), posts).moves == {}


def test_offsetting_uses_precomputed_feed(pbp, monkeypatch):
    """offsetting() takes the feed's fingerprints instead of re-classifying the
    whole feed for every posted power play (quadratic per poll)."""
    x, y = _players(pbp)
    pen, partner = _pen(pbp, 10, pbp.away.id, "10:36", x), _pen(pbp, 11, pbp.home.id, "10:36", y)
    (fp,) = _signatures(pbp, _feed(pbp, pen))
    feed = _feed(pbp, pen, partner)
    current = {e.fingerprint for e in events.tracked(feed)}

    def boom(*_a, **_k):
        raise AssertionError("tracked() called")

    monkeypatch.setattr(events, "tracked", boom)
    monkeypatch.setattr(events, "classify", boom)
    assert events.offsetting(feed, fp, current)
    assert not events.offsetting(feed, fp, {fp})
    assert not events.offsetting(_feed(pbp), fp, set())  # rescinded, not offsetting


def test_plan_resuming_an_interrupted_catch_up_posts_no_second_summary(pbp):
    first = plan(pbp, -1)
    assert first.catch_up is not None
    goals = of(Goal, first.events)
    # posting failed after the first goal: the retry keeps the catch-up's filter
    done = {goals[0].fingerprint}
    resumed = plan(pbp, goals[0].sort_order, done, resume_through=first.through)
    assert resumed.catch_up is None
    assert resumed.events == first.events[1:]
    assert resumed.through == first.through
    # without it, the retry floods (or summarises) the skipped events again
    assert plan(pbp, goals[0].sort_order, done) != resumed


def test_plan_resume_counts_only_later_events(pbp):
    mid = pbp.plays[len(pbp.plays) // 2].sort_order
    p = plan(pbp, -1, resume_through=mid)
    assert p.catch_up is not None  # the newer half is itself a big backlog
    assert all(isinstance(e, Goal | GameEnd) for e in p.events)


# --- a play skipped as malformed holds the cursor until it parses ---


def _malformed(pbp, sort_order):
    """pbp as parsed while the play at `sort_order` was malformed (skipped)."""
    plays = tuple(p for p in pbp.plays if p.sort_order != sort_order)
    return replace(pbp, plays=plays, skipped=(sort_order,))


def _fingerprints(evs):
    return [e.fingerprint for e in evs]


def test_plan_holds_the_cursor_below_a_malformed_goal_until_it_parses(pbp):
    goal = of(Goal, all_events(pbp, new_plays(pbp, 700)))[0]  # 804
    broken = _malformed(pbp, goal.sort_order)
    earlier = goals_upto(pbp, 700)
    first = plan(broken, 700, earlier)
    assert first.through == goal.sort_order - 1  # not past the skipped goal
    assert first.planned == pbp.plays[-1].sort_order
    later = [e for e in all_events(pbp, new_plays(pbp, 700)) if e != goal]
    assert _fingerprints(first.events) == _fingerprints(later)  # they don't wait for it

    # still malformed next poll: the events past the held cursor, all repeats now
    posted = set(_fingerprints(first.events)) | earlier
    again = plan(broken, first.through, posted)
    assert _fingerprints(again.events) == ["end:3", "game-end"]
    assert again.through == first.through

    # fixed: planned in sort order, the rest come back as repeats, cursor moves on
    fixed = plan(pbp, first.through, posted)
    assert _fingerprints(fixed.events) == [goal.fingerprint, "end:3", "game-end"]
    assert [e for e in fixed.events if e.fingerprint not in posted] == [goal]
    assert fixed.through == pbp.plays[-1].sort_order and fixed.reach is None


def test_plan_hold_is_bounded_by_the_caller(pbp):
    broken = _malformed(pbp, 804)
    released = plan(broken, 700, hold=())  # given up on: the cursor passes it
    assert released.through == pbp.plays[-1].sort_order and released.reach is None
    assert plan(broken, 700, hold={804}).through == 803


def test_plan_ignores_skipped_plays_outside_what_is_planned(pbp):
    last = pbp.plays[-1].sort_order
    below = replace(pbp, skipped=(500,))
    assert plan(below, 700).through == last  # the cursor passed it long ago
    after = replace(pbp, skipped=(last + 5,))
    assert plan(after, 700).through == last  # nothing planned past it yet
    assert plan(after, last, {"game-end"}).through == last


def test_play_with_unreadable_sort_order_does_not_hold_the_cursor(nhl_fixture):
    d = nhl_fixture("pbp_final")
    d["plays"].append({"typeDescKey": "goal", "periodDescriptor": {"number": 3}})
    feed = PlayByPlay.from_api(d)
    assert feed.skipped == ()
    assert plan(feed, 700).through == feed.plays[-1].sort_order


def test_held_catch_up_keeps_its_filter_on_the_next_polls(pbp):
    goals = of(Goal, all_events(pbp))
    broken = _malformed(pbp, goals[4].sort_order)
    first = plan(broken, -1)
    assert first.catch_up is not None and first.through == goals[4].sort_order - 1
    posted = set(_fingerprints(first.events))
    # next poll from the held cursor, resuming the catch-up: no second summary and
    # no flood of the power plays / periods it skipped
    again = plan(broken, first.through, posted, resume_through=first.planned)
    assert again.catch_up is None
    assert again.events == tuple(e for e in first.events if e.sort_order > first.through)
    fixed = plan(pbp, first.through, posted, resume_through=first.planned)
    assert fixed.catch_up is None
    assert [e for e in fixed.events if e.fingerprint not in posted] == [goals[4]]
    assert fixed.through == pbp.plays[-1].sort_order


@pytest.fixture
def shootout_pbp(nhl_fixture):
    """COL@MIN 2026020408: 3-3 after OT, COL wins the shootout 1-0 (4-3 final)."""
    return PlayByPlay.from_api(nhl_fixture("pbp_shootout"))


def test_shootout_game_end_carries_the_tally(shootout_pbp):
    (end,) = of(GameEnd, all_events(shootout_pbp))
    assert (end.winner, end.decided_in, str(end.score)) == ("COL", "SO", "COL 4 - 3 MIN")
    assert [(a.team, a.shooter, a.outcome) for a in end.shootout] == [
        ("MIN", "Maxim Shabanov", "wide right"),
        ("COL", "Nazem Kadri", "saved"),
        ("MIN", "Kirill Kaprizov", "wide right"),
        ("COL", "Gabriel Landeskog", "wide left"),
        ("MIN", "Matt Boldy", "saved"),
        ("COL", "Adam Beckman", "saved"),
        ("MIN", "Bobby Brink", "wide left"),
        ("COL", "Cale Makar", "goal"),
    ]
    assert [a.scored for a in end.shootout].count(True) == 1


def test_regulation_game_end_has_no_tally(pbp):
    (end,) = of(GameEnd, all_events(pbp))
    assert end.shootout == ()


def _start_of_so(feed):
    return next(p for p in feed.plays if p.type == "period-start" and p.period_type == "SO")


def test_rebase_after_provisional_sort_orders_are_renumbered(shootout_pbp):
    """The bot saw shootout plays at 9001-9003; the final feed ends at 851, so a
    9003 cursor hid the shootout start, its end and the win (vezina-2mo)."""
    posted = {"start:3", "end:3", "start:4", "end:4"}
    ot_end = next(p for p in shootout_pbp.plays if p.type == "period-end" and p.period == 4)
    start = events.rebase(shootout_pbp, 9003, posted)
    assert start == ot_end.sort_order
    p = plan(shootout_pbp, start, posted | goals_upto(shootout_pbp, start))
    assert [e.fingerprint for e in p.events] == ["start:5", "game-end"]
    assert p.catch_up is None


def test_rebase_keeps_ordinary_cursors(shootout_pbp):
    last = shootout_pbp.plays[-1].sort_order
    for cursor in (-1, 300, last, last + 8):  # republishes shift sort orders by a few
        assert events.rebase(shootout_pbp, cursor, {"game-end"}) == cursor


def test_rebase_with_nothing_announced_does_not_replay_the_game(shootout_pbp):
    last = shootout_pbp.plays[-1].sort_order
    assert events.rebase(shootout_pbp, 9003, set()) == last


def test_shootout_start_below_the_cursor_is_recovered_while_it_runs(shootout_pbp):
    import dataclasses

    from vezina.nhl.models import GameClock

    start = _start_of_so(shootout_pbp)
    attempts = tuple(p for p in shootout_pbp.plays if p.sort_order <= start.sort_order + 4)
    clock = GameClock(5, "SO", "00:00", False, False)
    running = dataclasses.replace(shootout_pbp, state="LIVE", plays=attempts, clock=clock)
    cursor = attempts[-1].sort_order  # the attempts were seen before the start
    goals = goals_upto(running, cursor)
    assert [e.fingerprint for e in plan(running, cursor, {"end:4", *goals}).events] == ["start:5"]
    assert plan(running, cursor, {"end:4", "start:5", *goals}).events == ()
    ot = dataclasses.replace(running, clock=GameClock(4, "OT", "03:00", True, False))
    assert events.missed(ot, cursor, goals) == []  # only while the shootout runs
