from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest

from vezina import names
from vezina.moderation.wordlists import WordMatcher
from vezina.swearjar.rules import (
    BackfillTally,
    MessageSwears,
    board_lines,
    counted_channel,
    counted_in,
    counted_message,
    family,
    feed_line,
    hidden_channel_name,
    offered,
    swears_in,
)

AT = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)


def test_feed_line_names_member_channel_time_and_total_never_the_word():
    line = feed_line(7, 42, AT, 1, 142)
    assert line == f"<@7> swore in <#42> · <t:{int(AT.timestamp())}:t> · total **142**"
    assert "🤬" not in line


def test_feed_line_without_a_channel_says_a_private_one():
    line = feed_line(7, None, AT, 2, 9)
    stamp = f"<t:{int(AT.timestamp())}:t>"
    assert line == f"<@7> swore in a private channel · {stamp} · total **9** · +2"


def test_feed_line_with_a_channel_name_shows_it_unlinked():
    line = feed_line(7, "penguins-general", AT, 1, 9)
    assert line.startswith("<@7> swore in #penguins-general · ")


def _channel(name, category):
    return SimpleNamespace(name=name, category=SimpleNamespace(name=category), parent=None)


@pytest.mark.parametrize(
    ("category", "shown"),
    [
        ("Pittsburgh Penguins", "room"),
        (names.HOCKEY, "room"),
        (names.STAFF, None),
        (names.ARCHIVE, None),
        ("Legacy 2", None),
    ],
)
def test_hidden_channel_name_names_all_but_staff_channels(category, shown):
    assert hidden_channel_name(_channel("room", category)) == shown


def test_hidden_channel_name_names_a_thread_by_its_parent():
    thread = SimpleNamespace(name="trade talk", parent=_channel("room", names.HOCKEY))
    assert hidden_channel_name(thread) == "room"
    staff = SimpleNamespace(name="t", parent=_channel(names.MODERATORS, names.STAFF))
    assert hidden_channel_name(staff) is None


def test_feed_line_shows_several_in_one_message():
    assert feed_line(7, 42, AT, 3, 145).endswith(" · total **145** · +3")


@pytest.mark.parametrize(
    ("channel", "category", "counted"),
    [
        (names.GENERAL, names.HOCKEY, True),
        ("tor-general", "Toronto Maple Leafs", True),
        ("lonely", None, True),
        (names.MODERATORS, names.STAFF, False),
        ("old-chat", names.ARCHIVE, False),
        ("old-chat", "Legacy 2", False),
        (names.EXILE, names.EXILE_CATEGORY, False),
        (names.EXILE, None, False),
        (names.SWEAR_JAR, names.COMMUNITY, False),
    ],
)
def test_counted_channel(channel, category, counted):
    assert counted_channel(channel, category) is counted


def test_family_is_the_word_and_the_listed_terms_starting_with_it():
    terms = {"fuck", "fucking", "fucker", "fck", "bumfuck", "shit", r"re:fu+ck"}
    assert family("fuck", terms) == {"fuck", "fucking", "fucker"}
    assert family("fucking", terms) == {"fucking"}
    assert family("damn", terms) == {"damn"}  # a word with no listed forms
    assert family(r"re:fu+ck", terms) == {r"re:fu+ck"}


def test_family_compares_normalized_spellings():
    terms = {"pr1c", "pr1ck", "prick", "prickhead", "pricks", "price", "sh1t", "shits"}
    assert family("pr1ck", terms) == {"pr1ck", "prick", "prickhead", "pricks"}
    assert family("pr1c", terms) == {"pr1c", "pr1ck", "prick", "prickhead", "pricks", "price"}
    assert family("shit", terms) == {"shit", "sh1t", "shits"}


@pytest.mark.parametrize(
    ("term", "typed", "shown"),
    [
        ("pr1ck", "", True),
        ("pr1ck", "pri", True),
        ("pr1ck", "PR1", True),
        ("pr1ck", "pricks", False),  # the cog adds the matcher's term for these
        ("fucking", "fuck", True),
        (r"re:Fu\W  ck", r"re:Fu\W ", True),
        (r"re:Fu\W  ck", r"re:fu\w", False),  # as listed: not casefolded
        (r"re:Fu\W  ck", "fu", False),
    ],
)
def test_offered(term, typed, shown):
    assert offered(term, typed) is shown


def test_board_lines():
    assert board_lines([(7, 12), (3, 4)]) == ["1. <@7> · **12**", "2. <@3> · **4**"]
    assert board_lines([]) == []


def chan(name, category=None, cid=8, parent=None):
    return SimpleNamespace(
        id=cid, name=name, category=SimpleNamespace(name=category), parent=parent
    )


GENERAL = chan(names.GENERAL, names.HOCKEY)
STAFF = chan(names.MODERATORS, names.STAFF, 9)


@pytest.mark.parametrize(
    ("channel", "counted"),
    [
        (GENERAL, True),
        (STAFF, False),
        (chan("trade talk", None, 80, parent=GENERAL), True),  # a thread: its parent decides
        (chan("case", None, 90, parent=STAFF), False),
        (chan(names.SWEAR_JAR, names.COMMUNITY), False),
    ],
)
def test_counted_in(channel, counted):
    assert counted_in(channel) is counted


def message(content="shit shit damn", channel=GENERAL, **kwargs):
    fields = {
        "id": 500,
        "guild": object(),
        "webhook_id": None,
        "author": SimpleNamespace(id=7, bot=False),
        "interaction_metadata": None,
        "type": discord.MessageType.default,
        "channel": channel,
        "content": content,
        "created_at": AT,
    }
    return SimpleNamespace(**(fields | kwargs))


@pytest.mark.parametrize(
    ("kwargs", "counted"),
    [
        ({}, True),
        ({"type": discord.MessageType.reply}, True),
        ({"guild": None}, False),  # a DM
        ({"webhook_id": 3}, False),
        ({"author": SimpleNamespace(id=7, bot=True)}, False),
        ({"interaction_metadata": object()}, False),  # an app's reply
        ({"type": discord.MessageType.pins_add}, False),
        ({"type": discord.MessageType.new_member}, False),
    ],
)
def test_counted_message(kwargs, counted):
    assert counted_message(message(**kwargs)) is counted


MATCHER = WordMatcher(frozenset({"shit", "damn"}))


def test_swears_in_a_counted_message():
    assert swears_in(message(), MATCHER) == MessageSwears(500, 8, 7, AT, {"shit": 2, "damn": 1})


@pytest.mark.parametrize(
    "found",
    [
        message("what a goal"),
        message(channel=STAFF),
        message(webhook_id=3),
    ],
)
def test_swears_in_nothing_to_count(found):
    assert swears_in(found, MATCHER) is None


def test_backfill_report():
    tally = BackfillTally(scanned=12345, counted=321, channels=40)
    assert tally.report() == (
        "Swear jar count done: 12,345 messages read in 40 channels and threads, "
        "321 swearing messages newly counted."
    )
    tally.skipped += ["<#1>", "<#2>"]
    assert tally.report().splitlines()[1:] == ["Skipped (no access): 2", "<#1>", "<#2>"]


def test_backfill_report_with_many_skipped_fits_a_message():
    tally = BackfillTally(skipped=[f"<#{10**17 + i}>" for i in range(200)])
    text = tally.report()
    assert len(text) <= 2000
    assert text.endswith("more")
