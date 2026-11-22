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
