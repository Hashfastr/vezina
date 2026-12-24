from datetime import UTC, datetime, timedelta

from vezina.services.text import MESSAGE_MAX
from vezina.skrum import logic

T0 = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)


def test_repost_content():
    assert logic.repost_content("  hi  ") == "hi"
    assert logic.repost_content("look", ["https://cdn/a.png"]) == "look\nhttps://cdn/a.png"
    assert logic.repost_content("", ["https://cdn/a.png"]) == "https://cdn/a.png"
    assert logic.repost_content("   ") is None
    long = logic.repost_content("x" * 3000)
    assert long is not None
    assert len(long) == MESSAGE_MAX and long.endswith("…") and long[:-1] == "x" * 1999
    assert logic.repost_content("x" * MESSAGE_MAX) == "x" * MESSAGE_MAX  # exactly fits: kept


def test_pick_messages_filters_sorts_and_skips_empty():
    since = T0 - logic.WINDOW
    msgs = [
        (2, T0, "second", []),
        (1, T0 - timedelta(minutes=1), "first", []),
        (3, T0, "not a target", []),
        (1, since - timedelta(seconds=1), "too old", []),
        (2, T0, "", []),  # sticker-only
        (1, since, "edge", []),
    ]
    picked = logic.pick_messages(msgs, [1, 2], since)
    assert picked == [
        logic.Moved(1, "edge"),
        logic.Moved(1, "first"),
        logic.Moved(2, "second"),
    ]


def test_target_problem():
    ok = {"is_self": False, "is_bot": False, "is_moderator": False}
    assert logic.target_problem(**ok) is None
    assert "yourself" in (logic.target_problem(**{**ok, "is_self": True}) or "")
    assert "Bots" in (logic.target_problem(**{**ok, "is_bot": True}) or "")
    assert "Moderators" in (logic.target_problem(**{**ok, "is_moderator": True}) or "")


def test_notices():
    text = logic.skrum_notice(["<@1>", "<@2>"], "#general", 3)
    assert (
        text.startswith("🥊 <@1> <@2>: take it here.") and "3 messages moved from #general" in text
    )
    assert "1 message moved" in logic.skrum_notice(["<@1>"], "#g", 1)
    assert "Nothing to move" in logic.skrum_notice(["<@1>"], "#g", 0)
    assert logic.source_notice(["<@1>"], "#skrum", 15) == (
        "➡️ <@1> moved to #skrum (muted here for 15 min)."
    )


def test_due():
    rows = [(10, 1, (T0 - timedelta(1)).isoformat()), (10, 2, (T0 + timedelta(1)).isoformat())]
    assert logic.due(rows, T0) == [(10, 1)]


def test_webhook_name():
    assert logic.webhook_name("Mitch") == "Mitch (moved)"
    assert logic.webhook_name("Vezina") == "Vezina (moved)"  # can't pass for the bot
    assert logic.webhook_name("  ") == "member (moved)"
    name = logic.webhook_name("DiscordFan clyde")
    assert "discord" not in name.lower() and "clyde" not in name.lower()
    assert name.replace("​", "") == "DiscordFan clyde (moved)"
    assert len(logic.webhook_name("x" * 100)) == 80


def test_move_summary_tells_what_moved_failed_and_stayed():
    plain = logic.move_summary(3, 0, 0, 2, 15)
    assert plain == "Moved 3 messages; muted 2 member(s) here for 15 min."
    text = logic.move_summary(3, 1, 2, 1, 5)
    assert text.startswith("Moved 2 messages; muted 1 member(s) here for 5 min.")
    assert "1 couldn't be reposted." in text
    assert text.endswith("2 left here: their links are still being checked.")
