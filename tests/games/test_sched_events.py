from datetime import UTC, datetime, timedelta

import pytest

from vezina.games.sched_events import (
    ACTIVE,
    CANCELLED,
    COMPLETED,
    CREATE_LEAD,
    DESCRIPTION_MAX,
    EVENT_CAP,
    EXTEND_TO,
    EXTEND_WITHIN,
    FORGET_AFTER,
    GAME_LENGTH,
    LOCATION_MAX,
    MAX_CREATES,
    SCHEDULED,
    STALE_AFTER,
    Create,
    Delete,
    Dismiss,
    Plan,
    Tracked,
    Update,
    adoptions,
    due_extensions,
    due_starts,
    event_description,
    event_location,
    event_name,
    event_spec,
    game_done,
    plan,
)
from vezina.nhl.models import ScheduledGame

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
DAYS = 14

BROADCASTS = (
    {"market": "N", "countryCode": "CA", "network": "SN", "sequenceNumber": 21},
    {"market": "N", "countryCode": "US", "network": "NHLN", "sequenceNumber": 35},
    {"market": "H", "countryCode": "US", "network": "CARNHL", "sequenceNumber": 434},
)


def game(
    game_id=1,
    hours: float = 24,
    *,
    away="EDM",
    home="CAR",
    state="FUT",
    schedule_state="OK",
    venue="Lenovo Center",
    neutral=False,
    broadcasts=(),
) -> ScheduledGame:
    return ScheduledGame(
        game_id,
        away,
        home,
        NOW + timedelta(hours=hours),
        state,
        schedule_state,
        venue=venue,
        neutral_site=neutral,
        broadcasts=tuple(broadcasts),
    )


def track(g: ScheduledGame, event_id: int | None = None, **kw) -> Tracked:
    """The row of an event made for `g` (up to date unless kw says otherwise)."""
    kw.setdefault("fingerprint", event_spec(g).fingerprint)
    eid = 1000 + g.id if event_id is None else event_id
    return Tracked(g.id, eid, g.start_utc, **kw)


def run(games=(), tracked=(), events=None, done=(), **kw) -> Plan:
    """plan() for `games`; `events` defaults to every tracked event, SCHEDULED."""
    tracked = list(tracked)
    if events is None:
        events = {t.event_id: SCHEDULED for t in tracked if t.event_id is not None}
    return plan(
        now=kw.pop("now", NOW),
        days=kw.pop("days", DAYS),
        schedule={g.id: g for g in games},
        tracked=tracked,
        events=events,
        done=set(done),
        **kw,
    )


def created(p: Plan) -> list[int]:
    return [c.spec.game_id for c in p.creates]


def deleted(p: Plan) -> dict[int, str]:
    return {d.game_id: d.reason for d in p.deletes}


# ---- rendering ---------------------------------------------------------------


def test_event_name_is_away_at_home():
    assert event_name("EDM", "CAR") == "Oilers at Hurricanes"
    assert event_name("XYZ", "CAR") == "XYZ at Hurricanes"  # unknown team: its abbrev


def test_event_location_arena_and_home_city():
    assert event_location(game()) == "Lenovo Center, Raleigh, NC"
    assert event_location(game(venue="  ")) == "Raleigh, NC"
    assert event_location(game(home="XYZ")) == "Lenovo Center"  # no known city


def test_event_location_neutral_site_is_arena_only():
    assert event_location(game(venue="Avicii Arena", neutral=True)) == "Avicii Arena"


def test_event_location_never_empty():
    assert event_location(game(venue="", neutral=True)) == "Carolina Hurricanes home game"
    assert event_location(game(venue="", home="XYZ")) == "XYZ home game"


def test_event_location_clipped():
    loc = event_location(game(venue="A" * 200))
    assert len(loc) == LOCATION_MAX and loc.endswith("…")


def test_event_description_is_networks_only():
    text = event_description(game(broadcasts=BROADCASTS))
    assert text == "🇺🇸 NHLN · CAR: CARNHL\n🇨🇦 SN"


def test_event_description_no_listings():
    assert event_description(game()) == "TV listings not announced yet"


def test_event_description_clipped():
    many = [
        {"market": "N", "countryCode": f"C{i}", "network": "N" * 40, "sequenceNumber": i}
        for i in range(60)
    ]
    text = event_description(game(broadcasts=many))
    assert len(text) == DESCRIPTION_MAX and text.endswith("…")


def test_event_spec_times_and_fingerprint():
    g = game()
    spec = event_spec(g)
    assert spec.game_id == 1 and spec.name == "Oilers at Hurricanes"
    assert (spec.start, spec.end) == (g.start_utc, g.start_utc + GAME_LENGTH)
    assert spec.location == event_location(g) and spec.description == event_description(g)
    assert spec.fingerprint == event_spec(game()).fingerprint
    others = {
        event_spec(game(hours=25)).fingerprint,
        event_spec(game(venue="Elsewhere")).fingerprint,
        event_spec(game(broadcasts=BROADCASTS)).fingerprint,
        spec.fingerprint,
    }
    assert len(others) == 4


# ---- game_done -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row_state", "api_state", "has_channels", "parked", "expected"),
    [
        ("archived", None, True, True, True),
        ("archived", "OFF", False, True, True),
        ("open", "LIVE", True, True, True),  # its channel is gone or parked
        ("open", "LIVE", True, False, False),  # channels open
        ("final", "OFF", True, False, False),  # over, but its channels are still open
        ("final", None, False, True, True),  # over and never had channels
        (None, "OFF", False, True, True),  # unknown to the games table, over
        (None, "FINAL", False, True, True),
        (None, "FUT", False, True, False),
        (None, "LIVE", False, True, False),
        ("scheduled", "FUT", False, True, False),
        (None, None, False, True, False),
    ],
)
def test_game_done(row_state, api_state, has_channels, parked, expected):
    assert game_done(row_state, api_state, has_channels, parked) is expected


# ---- plan: creating --------------------------------------------------------------


def test_plan_creates_every_game_in_window_earliest_first():
    games = [game(3, 48), game(1, 72), game(2, 2), game(4, 48)]
    p = run(games)
    assert created(p) == [2, 3, 4, 1]  # by start, then id
    assert p.creates[0] == Create(event_spec(games[2]))
    assert not (p.deletes or p.updates or p.dismisses or p.forget) and p.waiting == 0


def test_plan_skips_games_that_cannot_get_an_event():
    lead = CREATE_LEAD.total_seconds() / 3600
    games = [
        game(1, 24),
        game(2, DAYS * 24 + 1),  # past the window
        game(3, DAYS * 24),  # at the window's end: in
        game(4, lead),  # too close to puck drop
        game(5, -1, state="LIVE"),  # started
        game(6, 24, schedule_state="PPD"),  # postponed
        game(7, 24, state="OFF"),
        game(8, 24),  # done
        game(9, lead + 0.01),
    ]
    assert created(run(games, done=[8])) == [9, 1, 3]


def test_plan_nothing_to_do_when_events_match():
    games = [game(1, 2), game(2, 30)]
    p = run(games, [track(g) for g in games])
    assert p.empty and p == Plan()


def test_plan_max_creates_per_sync():
    games = [game(i, 1 + i) for i in range(MAX_CREATES + 10)]
    p = run(games)
    assert created(p) == list(range(MAX_CREATES))
    assert p.waiting == 10


def test_plan_max_creates_does_not_bump_for_games_left_waiting():
    tracked_games = [game(1, 10), game(2, 20), game(3, 30)]
    new = [game(4, 1), game(5, 2)]
    p = run([*tracked_games, *new], [track(g) for g in tracked_games], cap=3, max_creates=1)
    assert created(p) == [4]
    assert p.deletes == [Delete(3, 1003, "bumped for an earlier game")]  # not game 2 too
    assert p.waiting == 2


def test_plan_max_creates_still_updates_tracked_games():
    first = game(1, 2)
    later = game(2, 30)
    p = run([first, later], [track(later, fingerprint="old")], max_creates=0)
    assert not p.creates and p.waiting == 1
    assert p.updates == [Update(1002, event_spec(later), move=True)]


# ---- plan: the 100-event cap ----------------------------------------------------


def test_plan_fills_to_the_cap_with_foreign_events_and_reserve():
    games = [game(i, 1 + i) for i in range(EVENT_CAP + 20)]
    foreign = {9000 + i: SCHEDULED for i in range(7)} | {9100: ACTIVE}
    finished = {9200: COMPLETED, 9201: CANCELLED}  # not counted
    p = run(games, events=foreign | finished, reserve=5, max_creates=EVENT_CAP)
    slots = EVENT_CAP - 8 - 5
    assert created(p) == list(range(slots))  # earliest first
    assert p.waiting == len(games) - slots


def test_plan_full_guild_creates_nothing():
    foreign = {9000 + i: SCHEDULED for i in range(EVENT_CAP)}
    p = run([game()], events=foreign)
    assert not p.creates and p.waiting == 1


def test_plan_reserve_beyond_the_cap_creates_nothing():
    p = run([game()], reserve=EVENT_CAP + 5)
    assert not p.creates and p.waiting == 1


def test_plan_bumps_latest_event_for_an_earlier_game():
    tracked_games = [game(1, 10), game(2, 20), game(3, 30)]
    earlier = game(4, 5)
    p = run([*tracked_games, earlier], [track(g) for g in tracked_games], cap=3)
    assert created(p) == [4]
    assert p.deletes == [Delete(3, 1003, "bumped for an earlier game")]
    assert p.deletes[0].forget  # back in line as a new game
    assert p.waiting == 1 and not p.updates


def test_plan_shuffles_waiting_game_in_as_a_slot_frees():
    tracked_games = [game(1, 10), game(2, 20), game(3, 30)]
    waiting = game(4, 40)
    games = [*tracked_games, waiting]
    tracked = [track(g) for g in tracked_games]
    full = run(games, tracked, cap=3)
    assert not full.creates and not full.deletes and full.waiting == 1

    freed = run(games, tracked, cap=3, done=[1])
    assert deleted(freed) == {1: "game over"}
    assert created(freed) == [4] and freed.waiting == 0


def test_plan_foreign_event_taking_a_slot_bumps_latest():
    tracked_games = [game(1, 10), game(2, 20)]
    tracked = [track(g) for g in tracked_games]
    events = {1001: SCHEDULED, 1002: SCHEDULED, 9000: SCHEDULED}
    p = run(tracked_games, tracked, events=events, cap=2)
    assert p.deletes == [Delete(2, 1002, "bumped for an earlier game")]
    assert p.waiting == 1


def test_plan_started_events_kept_whatever_the_cap():
    live = game(1, -1, state="LIVE")
    upcoming = [game(2, 10), game(3, 20)]
    tracked = [track(live), *(track(g) for g in upcoming)]
    events = {1001: ACTIVE, 1002: SCHEDULED, 1003: SCHEDULED}
    p = run([live, *upcoming], tracked, events=events, cap=2)
    assert p.deletes == [Delete(3, 1003, "bumped for an earlier game")]  # not the live one
    assert p.waiting == 1


# ---- plan: deleting ---------------------------------------------------------------


def test_plan_deletes_events_of_done_games():
    games = [game(1, -2, state="OFF"), game(2, 10)]
    p = run(games, [track(g) for g in games], done=[1, 2])
    assert p.deletes == [Delete(1, 1001, "game over"), Delete(2, 1002, "game over")]
    assert not p.creates


def test_plan_deletes_completed_events():
    g = game(1, -4, state="OFF")
    p = run([g], [track(g)], events={1001: COMPLETED})
    assert p.deletes == [Delete(1, 1001, "game over")]


def test_plan_deletes_postponed_games_events():
    g = game(1, 24, schedule_state="PPD")
    p = run([g], [track(g)])
    assert p.deletes == [Delete(1, 1001, "postponed")] and not p.creates


def test_plan_deletes_games_moved_out_of_window():
    moved = game(1, DAYS * 24 + 5)
    stale = game(3, 30)
    tracked = [track(game(1, 30)), track(stale)]
    p = run([moved, game(3, 30, state="OFF")], tracked)
    assert deleted(p) == {1: "no longer scheduled", 3: "no longer scheduled"}
    assert not p.creates and not p.missing


def test_plan_deletes_unlisted_game_only_when_missing_twice():
    gone = game(2, 30)
    tracked = [track(gone)]
    first = run([], tracked)
    assert first.empty and first.missing == [2]  # maybe a bad schedule reply: kept
    second = run([], tracked, missing=first.missing)
    assert deleted(second) == {2: "no longer scheduled"} and not second.missing
    listed = run([gone], tracked, missing=[2])
    assert listed.empty and not listed.missing


def test_plan_unlisted_game_keeps_its_slot():
    unlisted, new = game(1, 30), game(2, 10)
    p = run([new], [track(unlisted)], cap=1)
    assert p.missing == [1] and not p.creates and p.waiting == 1


def test_plan_moves_rescheduled_game_event():
    old = game(1, 30)
    moved = game(1, 50)
    p = run([moved], [track(old)])
    assert p.updates == [Update(1001, event_spec(moved), move=True)]
    assert not p.deletes and not p.creates


def test_plan_updates_event_when_it_changes():
    g = game(1, 30, broadcasts=BROADCASTS)
    p = run([g], [track(game(1, 30))])
    assert p.updates == [Update(1001, event_spec(g), move=True)]
    same = run([g], [track(g)])
    assert same.empty


# ---- plan: started games -----------------------------------------------------------


def test_plan_started_event_updated_without_moving():
    g = game(1, -0.5, state="LIVE", broadcasts=BROADCASTS)
    p = run([g], [track(game(1, -0.5, state="LIVE"))], events={1001: ACTIVE})
    assert p.updates == [Update(1001, event_spec(g), move=False)]
    assert not p.deletes and p.waiting == 0


def test_plan_started_scheduled_event_kept():
    g = game(1, -0.5, state="LIVE")
    assert run([g], [track(g)]).empty  # still SCHEDULED: due_starts starts it


def test_plan_active_event_kept_though_start_is_later():
    g = game(1, 1)  # started early by hand
    assert run([g], [track(g)], events={1001: ACTIVE}).empty


def test_plan_started_event_without_schedule_kept_until_stale():
    g = game(1, -3, state="LIVE")
    tracked = [track(g)]
    assert run([], tracked, events={1001: ACTIVE}).empty  # off today's schedule
    stale = run([], tracked, events={1001: ACTIVE}, now=g.start_utc + STALE_AFTER)
    assert stale.deletes == [Delete(1, 1001, "game over")]


# ---- plan: dismissed ----------------------------------------------------------------


def test_plan_event_deleted_by_hand_is_dismissed_not_recreated():
    g = game(1, 30)
    p = run([g], [track(g)], events={})
    assert p.dismisses == [Dismiss(1, 1001, by_hand=True)]
    assert not p.creates and not p.deletes


def test_plan_event_cancelled_by_hand_is_dismissed_and_tidied():
    g = game(1, 30)
    p = run([g], [track(g)], events={1001: CANCELLED})
    assert p.dismisses == [Dismiss(1, 1001, by_hand=True)]
    assert p.deletes == [Delete(1, 1001, "cancelled", forget=False)]
    assert not p.creates


def test_plan_event_gone_after_puck_drop_not_by_hand():
    g = game(1, -4, state="LIVE")
    p = run([g], [track(g)], events={})
    assert p.dismisses == [Dismiss(1, 1001, by_hand=False)]


def test_plan_dismissed_game_never_recreated_then_forgotten():
    g = game(1, 30)
    row = Tracked(1, None, g.start_utc, dismissed=True)
    p = run([g], [row])
    assert p.empty and not p.creates
    later = g.start_utc + FORGET_AFTER
    assert run([], [row], now=later).forget == [1]


def test_plan_forgets_stray_rows():
    g = game(1, 30)
    p = run([g], [Tracked(1, None, g.start_utc)])
    assert p.forget == [1]
    assert not p.creates  # recreated next sync, once the row is gone


def test_plan_dismissed_rows_do_not_hold_slots():
    g = game(1, 30)
    dismissed = Tracked(2, None, g.start_utc, dismissed=True)
    assert created(run([g], [dismissed], cap=1)) == [1]


# ---- adoptions ------------------------------------------------------------------------


def test_adoptions_match_name_and_start_of_untracked_games():
    games = [game(1, 10), game(2, 20, away="TOR"), game(3, 30)]
    tracked = [track(games[2])]
    name = "Oilers at Hurricanes"
    untracked = {
        502: (name, games[0].start_utc),
        501: (name, games[0].start_utc),  # a second duplicate: lowest id wins
        503: (name, games[1].start_utc),  # wrong name
        504: ("Maple Leafs at Hurricanes", games[1].start_utc + timedelta(hours=1)),  # wrong time
        505: (name, games[2].start_utc),  # its game is tracked already
    }
    assert adoptions({g.id: g for g in games}, tracked, untracked) == {1: 501}
    assert adoptions({}, [], untracked) == {}


# ---- due_extensions --------------------------------------------------------------------


def test_due_extensions():
    start = NOW - timedelta(hours=3)
    soon = NOW + EXTEND_WITHIN
    rows = [
        Tracked(1, 11, start),  # ends soon: extended
        Tracked(2, 12, start),  # ends later
        Tracked(3, 13, start),  # done
        Tracked(4, 14, start, dismissed=True),
        Tracked(5, None, start),
        Tracked(6, 16, NOW + timedelta(minutes=1)),  # not started
        Tracked(7, 17, start),  # not live in the guild
        Tracked(8, 18, NOW - STALE_AFTER + timedelta(minutes=20)),  # capped
        Tracked(9, 19, NOW - STALE_AFTER),  # at the cap: not extended
        Tracked(10, 20, start),  # end already past (Discord not caught up)
    ]
    ends = {
        11: soon,
        12: soon + timedelta(seconds=1),
        13: soon,
        14: soon,
        16: soon,
        18: NOW + timedelta(minutes=10),
        19: NOW,
        20: NOW - timedelta(minutes=1),
    }
    assert due_extensions(rows, ends, {3}, NOW) == [
        (1, 11, NOW + EXTEND_TO),
        (8, 18, NOW + timedelta(minutes=20)),
        (10, 20, NOW + EXTEND_TO),
    ]


# ---- due_starts ------------------------------------------------------------------------


def test_due_starts():
    start = NOW - timedelta(minutes=1)
    rows = [
        Tracked(1, 11, start),  # due
        Tracked(2, 12, NOW + timedelta(minutes=1)),  # not yet
        Tracked(3, 13, start),  # already active
        Tracked(4, 14, start, dismissed=True),
        Tracked(5, None, start),
        Tracked(6, 16, NOW - GAME_LENGTH),  # over
        Tracked(7, 17, start),  # not in the guild
        Tracked(8, 18, NOW),  # at puck drop
    ]
    events = {11: SCHEDULED, 12: SCHEDULED, 13: ACTIVE, 14: SCHEDULED, 16: SCHEDULED, 18: SCHEDULED}
    assert due_starts(rows, events, NOW) == [(1, 11), (8, 18)]
