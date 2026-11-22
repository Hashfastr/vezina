from vezina.games import sim
from vezina.games.events import CatchingUp, GameEnd, PeriodStart
from vezina.nhl.models import PlayByPlay


def test_script_is_every_event_in_order_without_catch_up(nhl_fixture):
    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    events = sim.script(pbp)
    assert len(events) == 11 + 11 + 3 + 3 + 1
    assert isinstance(events[0], PeriodStart) and isinstance(events[-1], GameEnd)
    assert [e.sort_order for e in events] == sorted(e.sort_order for e in events)
    assert not any(isinstance(e, CatchingUp) for e in events)


def test_banner():
    text = sim.banner("EDM", "CAR", 7, 29)
    assert text.startswith("🧪 **Simulation** of EDM at CAR (game 7): 29 live events.")


def test_script_dedupes_republished_plays(nhl_fixture):
    """The NHL republishes plays under a new sortOrder (a goal with its assists
    filled in, a period start again): one event each, latest content, first place."""
    import dataclasses

    from vezina.games.events import Goal

    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    before = sim.script(pbp)
    goal = next(p for p in pbp.plays if p.type == "goal")
    start = next(p for p in pbp.plays if p.type == "period-start")
    early = dataclasses.replace(
        goal, sort_order=goal.sort_order - 1, details={**goal.details, "assist1PlayerId": None}
    )
    again = dataclasses.replace(start, sort_order=pbp.plays[-1].sort_order + 1)
    plays = sorted([*pbp.plays, early, again], key=lambda p: p.sort_order)
    events = sim.script(dataclasses.replace(pbp, plays=tuple(plays)))
    assert len(events) == len(before)
    first_goal = next(e for e in events if isinstance(e, Goal))
    assert first_goal == next(e for e in before if isinstance(e, Goal))  # the final version
