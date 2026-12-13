from datetime import UTC, datetime

import pytest

from vezina.boarding.rules import Stats, copy_content, fit_attachments, header, qualifies


def test_stats_from_sums():
    s = Stats.from_sums(4, 2 + 4 + 4 + 6, 4 + 16 + 16 + 36)  # 2, 4, 4, 6
    assert s.mean == 4 and s.std == pytest.approx(2**0.5)
    assert s.bar == pytest.approx(4 + 2**0.5)
    assert Stats.from_sums(0, 0, 0) == Stats(0, 0.0, 0.0)


def test_needs_more_than_one_standard_deviation_above_the_average():
    stats = Stats(50, 2.0, 1.5)  # bar 3.5
    assert not qualifies(3, stats, min_reactors=3, min_history=20)
    assert qualifies(4, stats, min_reactors=3, min_history=20)


def test_floor_and_history():
    flat = Stats(50, 1.0, 0.0)  # everyone gets one reactor: 2 beats the bar
    assert not qualifies(2, flat, min_reactors=3, min_history=20)
    assert qualifies(3, flat, min_reactors=3, min_history=20)
    assert not qualifies(99, Stats(19, 1.0, 0.0), min_reactors=3, min_history=20)
    assert not qualifies(99, Stats(0, 0.0, 0.0), min_reactors=3, min_history=0)


def test_header_says_how_many_who_where_when():
    text = header(
        reactors=12,
        emojis=["😂", "🔥"],
        author="<@7>",
        channel="<#5>",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        jump_url="https://discord.com/channels/1/5/9",
    )
    assert text.startswith("🛫 **12 people** reacted 😂 🔥\n")
    assert "<@7> in <#5>" in text and "<t:1767225600:f>" in text
    assert "[Jump](https://discord.com/channels/1/5/9)" in text
    one = header(
        reactors=1, emojis=[], author="a", channel="c", created_at=datetime.now(UTC), jump_url="u"
    )
    assert one.startswith("🛫 **1 person** reacted\n")


def test_copy_content_is_never_empty():
    assert copy_content("  hi ", ["https://cdn/x.png"]) == "hi\nhttps://cdn/x.png"
    assert copy_content("", []) == "*(no text)*"
    assert len(copy_content("x" * 3000)) <= 2000


def test_fit_attachments():
    assert fit_attachments([5, 5, 5], 10) == [True, True, False]
    assert fit_attachments([20, 5], 10) == [False, True]
    assert fit_attachments([1] * 11, 100) == [True] * 10 + [False]
