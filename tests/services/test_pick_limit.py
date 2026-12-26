from vezina.services import pick_limit
from vezina.services.pick_limit import PickLimit


def test_picks_past_the_limit_are_too_fast_until_the_window_passes(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: clock[0])
    limit = PickLimit(3, 10.0)
    assert [limit.too_fast(1) for _ in range(4)] == [False, False, False, True]
    assert not limit.too_fast(2)  # per member
    clock[0] += 10.0
    assert not limit.too_fast(1)


def test_separate_limits_keep_separate_budgets(monkeypatch):
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: 0.0)
    teams, roles = PickLimit(1, 60.0), PickLimit(1, 60.0)
    assert not teams.too_fast(1)
    assert not roles.too_fast(1)
    assert teams.too_fast(1) and roles.too_fast(1)


def test_members_without_recent_picks_are_forgotten(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: clock[0])
    limit = PickLimit(5, 60.0)
    for uid in range(10):
        limit.too_fast(uid)
    clock[0] += 60.0
    limit.too_fast(99)
    assert set(limit.recent) == {99}
