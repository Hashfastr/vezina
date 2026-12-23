from vezina.roles.events_lockdown import (
    ABOVE_BOT,
    HELD_BY_BOT,
    OverwriteInfo,
    RoleInfo,
    RoleStrip,
    event_verdict,
    labels,
    manual_note,
    overwrites_to_clear,
    plan_roles,
    role_label,
    summary,
)

BOTH = frozenset({"create_events", "manage_events"})
CREATE = frozenset({"create_events"})
NONE: frozenset[str] = frozenset()


def info(rid, name, flags=BOTH, *, staff=False, own=False, editable=True, held_by_bot=False):
    return RoleInfo(
        rid, name, flags, staff=staff, own=own, editable=editable, held_by_bot=held_by_bot
    )


def test_roles_granting_event_perms_are_stripped_but_staff_and_the_bots_own():
    roles = [
        info(1, "@everyone", CREATE),
        info(2, "Fans", NONE),
        info(3, "Event Host", BOTH, editable=False),
        info(4, "Moderator", staff=True),
        info(5, "Vezina", own=True),
        info(6, "Server Booster", CREATE),
        info(7, "Helpers", BOTH, held_by_bot=True),
        info(8, "Other Bot", BOTH),  # another bot's role is no exception
    ]
    assert plan_roles(roles) == [
        RoleStrip(1, "@everyone", CREATE, None),
        RoleStrip(3, "Event Host", BOTH, ABOVE_BOT),
        RoleStrip(6, "Server Booster", CREATE, None),
        RoleStrip(7, "Helpers", BOTH, HELD_BY_BOT),
        RoleStrip(8, "Other Bot", BOTH, None),
    ]


def test_only_unexempt_overwrites_allowing_event_perms_are_cleared():
    overwrites = [
        OverwriteInfo(1, CREATE, exempt=False),
        OverwriteInfo(2, NONE, exempt=False),
        OverwriteInfo(3, BOTH, exempt=True),
    ]
    assert overwrites_to_clear(overwrites) == [1]


def test_labels_and_notes():
    assert labels(["manage_events", "create_events"]) == "Create Events, Manage Events"
    assert role_label("@everyone") == "@everyone" and role_label("Fans") == "@Fans"
    note = manual_note(RoleStrip(3, "Event Host", CREATE, ABOVE_BOT), ABOVE_BOT)
    assert note == (
        "⚠️ Remove Create Events from @Event Host yourself (Server Settings → Roles; "
        "it sits above the bot's role): only moderators may add events."
    )


def test_summary():
    assert summary(0, 0) is None
    assert summary(1, 0) == "Create/Manage Events taken from 1 role (moderators only)"
    assert summary(2, 3) == (
        "Create/Manage Events taken from 2 roles and 3 channel overwrites (moderators only)"
    )


def test_event_verdict_keeps_the_bots_and_staff_events_only():
    assert event_verdict(99, 99, None) == "keep"  # the bot's own game event
    assert event_verdict(5, 99, True) == "keep"  # a moderator's
    assert event_verdict(5, 99, False) == "delete"  # anyone else, bots included
    assert event_verdict(None, 99, None) == "unknown"  # never deleted on a guess
    assert event_verdict(5, 99, None) == "unknown"
