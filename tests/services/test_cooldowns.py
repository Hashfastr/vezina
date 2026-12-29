from datetime import UTC, datetime, timedelta

from vezina.services.cooldowns import Cooldown

T0 = datetime(2026, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def test_one_use_by_default():
    cd = Cooldown(5 * MIN)
    assert cd.wait(1, T0) is None
    assert cd.wait(1, T0 + MIN) == 4 * MIN
    assert cd.wait(2, T0 + MIN) is None  # per member
    assert cd.wait(1, T0 + 5 * MIN) is None


def test_a_few_uses_per_window_waits_for_the_oldest():
    cd = Cooldown(10 * MIN, uses=3)
    assert [cd.wait(1, T0 + n * MIN) for n in range(3)] == [None, None, None]
    assert cd.wait(1, T0 + 4 * MIN) == 6 * MIN  # the first use frees up at T0 + 10
    assert cd.wait(1, T0 + 10 * MIN) is None  # it did; the second's still counted
    assert cd.wait(1, T0 + 10 * MIN) == MIN  # three in the window again (T0+1, +2, +10)


def test_a_refused_use_is_not_counted():
    cd = Cooldown(10 * MIN, uses=2)
    cd.wait(1, T0)
    cd.wait(1, T0 + 5 * MIN)
    assert cd.wait(1, T0 + 9 * MIN) == MIN
    assert cd.wait(1, T0 + 10 * MIN) is None  # the refusal at +9 didn't push it back


def test_forget_gives_the_last_use_back():
    cd = Cooldown(10 * MIN, uses=2)
    cd.wait(1, T0)
    cd.wait(1, T0 + MIN)
    cd.forget(1)
    assert cd.wait(1, T0 + 2 * MIN) is None
    cd.forget(1)
    cd.forget(1)
    cd.forget(1)  # nothing left to give back: no error
    assert cd.wait(1, T0 + 3 * MIN) is None


def test_members_with_no_recent_use_are_forgotten():
    cd = Cooldown(MIN)
    cd.wait(1, T0)
    cd.wait(2, T0 + 2 * MIN)
    assert set(cd._used) == {2}
