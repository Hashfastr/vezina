from datetime import UTC, datetime, timedelta

from vezina.odds import schedule
from vezina.odds.cache import Usage
from vezina.odds.schedule import (
    Target,
    budget_allows,
    credits_left,
    free_due,
    free_windows,
    game_days,
    metered_due,
    next_free,
    next_metered,
    refresh_targets,
    waves,
)

# a Saturday: puck drops 19:00 and 19:30 ET (00:00, 00:30 UTC), 22:00 ET (03:00 UTC)
D = datetime(2026, 12, 27, 0, tzinfo=UTC)
SATURDAY = [D, D + timedelta(minutes=30), D + timedelta(hours=3)]
SUNDAY = [D + timedelta(days=1, hours=-5)]  # 14:00 ET the next day
FIRST, WAVE = (600, 120, 30), (30,)
GAP = timedelta(minutes=15)


def m(minutes: float) -> datetime:
    """Minutes from the Saturday's first puck drop."""
    return D + timedelta(minutes=minutes)


def test_game_days_and_waves():
    assert game_days(SATURDAY + SUNDAY + [D]) == [SATURDAY, SUNDAY]
    assert waves(SATURDAY) == [D, D + timedelta(hours=3)]  # 19:30 is in the 19:00 wave


def test_targets_before_the_first_puck_drop_and_each_later_wave():
    targets = refresh_targets(SATURDAY + SUNDAY, FIRST, WAVE)
    assert [t.at for t in targets[:4]] == [m(-600), m(-120), m(-30), m(150)]
    assert {t.puck_drop for t in targets[:3]} == {D}
    assert targets[3].puck_drop == m(180)
    sunday = SUNDAY[0]
    assert [t.at for t in targets[4:]] == [sunday - timedelta(minutes=n) for n in FIRST]
    assert refresh_targets([], FIRST, WAVE) == []


def test_metered_due_once_per_target_until_its_puck_drop():
    targets = refresh_targets(SATURDAY, FIRST, WAVE)
    assert not metered_due(targets, None, m(-601), GAP)
    assert metered_due(targets, None, m(-600), GAP)
    assert not metered_due(targets, m(-600), m(-500), GAP)  # done (a failed call counts)
    assert metered_due(targets, m(-600), m(-120), GAP)
    # a restart past several targets: one call catches up
    assert metered_due(targets, m(-1440), m(-60), GAP)
    assert not metered_due(targets, m(-60), m(-55), GAP)
    # targets closer than the minimum gap share a call
    assert not metered_due(targets, m(-40), m(-30), GAP)
    assert metered_due(targets, m(-40), m(-25), GAP)
    # past the first wave's puck drop its targets lapse; the later wave's is ahead
    assert not metered_due(targets, m(-600), m(10), GAP)
    assert metered_due(targets, m(-25), m(150), GAP)
    assert not metered_due(targets, m(150), m(200), GAP)  # every puck drop passed


def test_free_source_refreshes_every_gap_on_game_days_only():
    windows = free_windows(SATURDAY, FIRST)
    assert windows == [(m(-600), m(180))]
    assert not free_due(windows, None, m(-601), GAP)
    assert free_due(windows, None, m(-600), GAP)
    assert not free_due(windows, m(-600), m(-590), GAP)
    assert free_due(windows, m(-600), m(-585), GAP)
    assert not free_due(windows, m(170), m(180), GAP)  # the last puck drop: done
    assert free_windows([], FIRST) == []  # no games: no calls


def test_next_call():
    targets = refresh_targets(SATURDAY, FIRST, WAVE)
    assert next_metered(targets, None, m(-700), GAP) == m(-600)
    assert next_metered(targets, m(-600), m(-500), GAP) == m(-120)
    assert next_metered(targets, None, m(-100), GAP) == m(-100)  # due now
    assert next_metered(targets, m(-29), m(-28), GAP) == m(150)
    assert next_metered(targets, m(150), m(160), GAP) is None
    windows = free_windows(SATURDAY, FIRST)
    assert next_free(windows, None, m(-700), GAP) == m(-600)
    assert next_free(windows, m(-100), m(-95), GAP) == m(-85)
    assert next_free(windows, m(179), m(179), GAP) is None
    assert next_free([], None, m(0), GAP) is None
    assert Target(m(0), m(30)).at == m(0)


def test_credits_left_counts_the_larger_use_and_never_more_than_remain():
    assert credits_left(500, 30, None) == 470
    assert credits_left(500, 30, Usage(3, None, None)) == 470
    assert credits_left(500, 30, Usage(3, 90, 410)) == 410  # used elsewhere on the key too
    assert credits_left(500, 30, Usage(3, 20, 100)) == 100  # the plan has less than configured
    assert credits_left(500, 30, Usage(3, 20, None)) == 470  # calls since its report count
    assert credits_left(500, 600, None) == 0


def test_budget_keeps_the_reserve_for_on_demand_refreshes():
    assert budget_allows(103, 3, 100, on_demand=False)
    assert not budget_allows(102, 3, 100, on_demand=False)
    assert budget_allows(3, 3, 100, on_demand=True)
    assert not budget_allows(2, 3, 100, on_demand=True)


def test_days_left_in_the_month_today_included():
    assert schedule.month_end(datetime(2026, 12, 26, 4, 53, tzinfo=UTC)) == datetime(
        2027, 1, 1, tzinfo=UTC
    )
    assert schedule.days_left(datetime(2026, 12, 26, 4, 53, tzinfo=UTC)) == 6
    assert schedule.days_left(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == 1
    assert schedule.days_left(datetime(2027, 2, 1, tzinfo=UTC)) == 28


def test_props_allowance_spreads_what_is_left_of_the_month():
    # the free plan: 500 a month, 100 kept back, 30 days left -> 13 a day
    assert schedule.props_allowance(100, 500, 100, 30) == 13
    # a paid plan: the configured cap binds
    assert schedule.props_allowance(100, 20_000, 100, 30) == 100
    # the last day of the month may spend what's left
    assert schedule.props_allowance(100, 160, 100, 1) == 60
    # nothing left beyond the reserve: nothing
    assert schedule.props_allowance(100, 90, 100, 5) == 0
