from datetime import UTC, datetime, timedelta

import pytest

from vezina.modlog.format import (
    PRAISE_ENTRY_MAX,
    QUOTE_SHOWN,
    UNREAD,
    AuditInfo,
    Quote,
    audit_line,
    delete_line,
    excerpt,
    files_note,
    join_line,
    leave_line,
    pack,
    praise_entry,
    quote_line,
    span,
    stamp,
    without_private_roles,
)

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
BOT = 99
PRIVATE = {"Junior", "Male"}


def audit(action, **kw):
    return audit_line(AuditInfo(action, **kw), BOT, PRIVATE, NOW)


def test_span():
    assert span(timedelta(seconds=40)) == "40s"
    assert span(timedelta(minutes=10, seconds=5)) == "10m"
    assert span(timedelta(hours=3)) == "3h"
    assert span(timedelta(days=400)) == "1y"
    assert span(timedelta(seconds=-5)) == "0s"


def test_stamp_is_a_discord_short_time_or_with_the_date():
    assert stamp(NOW) == f"<t:{int(NOW.timestamp())}:t>"
    assert stamp(NOW, dated=True) == f"<t:{int(NOW.timestamp())}:f>"


def test_join_flags_new_accounts():
    old = join_line(1, "bob", NOW - timedelta(days=800), NOW, 7)
    assert old == "📥 <@1> `bob` joined · account 2y"
    assert join_line(1, "bob", NOW - timedelta(days=2), NOW, 7).endswith("2d 🆕")


def test_leave_and_delete():
    assert leave_line(1, "bob") == "📤 <@1> `bob` left"
    line = delete_line(1, 5, "hello\n  there", files=2)
    assert line == "🗑️ <@1> in <#5>: hello there +2 files"
    assert delete_line(1, 5, "", files=1) == "🗑️ <@1> in <#5> +1 file"
    assert len(delete_line(1, 5, "x" * 1000)) < 400


def test_delete_line_defangs_links():
    line = delete_line(1, 5, "free nitro [claim](https://evil.gg/x) or evil.gg")
    assert line == "🗑️ <@1> in <#5>: free nitro claim (`https://evil[.]gg/x`) or `evil[.]gg`"


def test_pack_fills_messages_and_clips_long_lines():
    assert pack(["a", "b"]) == ["a\nb"]
    chunks = pack(["x" * 15, "y" * 15, "z"], limit=32)
    assert chunks == ["x" * 15 + "\n" + "y" * 15, "z"]
    assert pack(["w" * 50], limit=10) == ["w" * 9 + "…"]
    assert pack([]) == []


def test_ban_kick_unban_with_reason():
    assert audit("ban", user_id=1, target_id=2, reason="spam") == "🔨 <@1> banned <@2> — spam"
    assert audit("kick", user_id=1, target_id=2) == "👢 <@1> kicked <@2>"
    assert audit("unban", user_id=1, target_id=2) == "♻️ <@1> unbanned <@2>"


def test_bot_bans_and_timeouts_are_shown():
    assert audit("ban", user_id=BOT, target_id=2) == "🔨 <@99> banned <@2>"


def test_timeout_and_lift():
    until = (NOW + timedelta(minutes=60)).isoformat()
    changes = [{"key": "communication_disabled_until", "new_value": until}]
    assert audit("member_update", user_id=1, target_id=2, changes=changes) == (
        "🔇 <@1> timed out <@2> for 1h"
    )
    lifted = [{"key": "communication_disabled_until", "old_value": until}]
    assert audit("member_update", user_id=1, target_id=2, changes=lifted) == (
        "🔊 <@1> lifted the timeout of <@2>"
    )


def test_nick_changes_by_others_only():
    changes = [{"key": "nick", "old_value": "a", "new_value": "b"}]
    assert audit("member_update", user_id=1, target_id=2, changes=changes) == (
        "✏️ <@1> renamed <@2>: ||a|| → ||b||"
    )
    assert audit("member_update", user_id=2, target_id=2, changes=changes) is None


def test_nick_reset_by_the_bot_shows_no_live_link_or_bare_slur():
    # the bot resetting a flagged nickname: the old one is what it was flagged for
    old = "[free  nitro](https://x.co)||@everyone"
    changes = [{"key": "nick", "old_value": old, "new_value": None}]
    line = audit("member_update", user_id=BOT, target_id=2, changes=changes)
    assert line == (
        "✏️ <@99> renamed <@2>: ||free nitro (`https://x[.]co`)\\|\\|@\u200beveryone|| → —"
    )


def test_role_updates_skip_private_roles_and_the_bot():
    changes = [
        {"key": "$add", "new_value": [{"id": "1", "name": "Junior"}, {"id": "2", "name": "VIP"}]},
        {"key": "$remove", "new_value": [{"id": "3", "name": "Old"}]},
    ]
    assert audit("member_role_update", user_id=1, target_id=2, changes=changes) == (
        "🏷️ <@1> roles of <@2>: +VIP -Old"
    )
    only_private = [{"key": "$add", "new_value": [{"id": "1", "name": "Male"}]}]
    assert audit("member_role_update", user_id=1, target_id=2, changes=only_private) is None
    assert audit("member_role_update", user_id=BOT, target_id=2, changes=changes) is None


def test_message_deletes():
    line = audit("message_delete", user_id=1, target_id=2, channel_id=5, count=3)
    assert line == "🗑️ <@1> deleted 3 msg by <@2> in <#5>"
    assert audit("message_delete", user_id=BOT, target_id=2, channel_id=5) is None
    purge = audit("message_bulk_delete", user_id=BOT, target_id=5, count=20)
    assert purge == "🧹 <@99> purged 20 messages in <#5>"


def test_structure_changes_by_people_not_the_bot():
    created = [{"key": "name", "new_value": "lounge"}]
    assert audit("channel_create", user_id=1, target_id=5, changes=created) == (
        "📁 <@1> created #lounge"
    )
    assert audit("channel_create", user_id=BOT, target_id=5, changes=created) is None
    assert audit("channel_update", user_id=1, target_id=5) == "📁 <@1> edited <#5>"
    assert audit("overwrite_update", user_id=1, target_id=5) == (
        "🔐 <@1> changed permissions in <#5>"
    )
    assert audit("overwrite_create", user_id=BOT, target_id=5) is None
    role = [{"key": "name", "new_value": "Helpers"}]
    assert audit("role_create", user_id=1, target_id=7, changes=role) == (
        "🎭 <@1> created role @Helpers"
    )
    assert audit("webhook_create", user_id=BOT) is None
    assert audit("invite_create", user_id=1) is None


def test_automod():
    line = audit("automod_block_message", target_id=2, channel_id=5, rule="links")
    assert line == "🤖 AutoMod blocked <@2> in <#5> (links)"


def test_without_private_roles():
    changes = [
        {"key": "$add", "new_value": [{"name": "Junior"}]},
        {"key": "$remove", "new_value": [{"name": "Male"}, {"name": "VIP"}]},
        {"key": "nick", "new_value": "x"},
    ]
    assert without_private_roles(changes, PRIVATE) == [
        {"key": "$remove", "new_value": [{"name": "VIP"}]},
        {"key": "nick", "new_value": "x"},
    ]


# --- Passive praise -------------------------------------------------------------

JUMP = "https://discord.com/channels/1/10/300"
BIG_ID = 123456789012345678  # a snowflake's length
BIG_JUMP = f"https://discord.com/channels/{BIG_ID}/{BIG_ID}/{BIG_ID}"


def test_files_note():
    assert (files_note(0), files_note(1), files_note(3)) == ("", "+1 file", "+3 files")


def test_excerpt_is_one_line_defanged_and_fits_its_limit():
    assert excerpt("hello\n  there", 50) == "hello there"
    assert excerpt("x" * 200, 10) == "x" * 9 + "…"
    assert excerpt("see evil.gg/x", 50) == "see `evil[.]gg/x`"
    assert excerpt("", 10) == ""
    # defanging lengthens a text ("." -> "[.]", escapes): it is cut shorter first
    for text in ("a.bc " * 100, "`|<[]\\" * 100, "https://x.co/" + "a.b" * 300):
        shown = excerpt(text, 150)
        assert 0 < len(shown) <= 150
        assert "x.co" not in shown


def test_quote_line_shows_the_author_time_text_and_files():
    head = f"> {stamp(NOW)} <@7>: "
    line = quote_line(Quote(7, NOW, "what a\nsnipe", files=2), 150)
    assert line == f"{head}what a snipe +2 files"
    assert quote_line(Quote(7, NOW, "", files=1), 150) == f"{head}+1 file"
    assert quote_line(Quote(7, NOW, "  "), 150) == f"{head}(no text)"
    assert quote_line(Quote(7, NOW, "y" * 400), 150) == head + "y" * 149 + "…"
    assert (
        quote_line(Quote(7, NOW, "hi"), 150, dated=True) == f"> {stamp(NOW, dated=True)} <@7>: hi"
    )


def test_a_webhook_post_is_quoted_by_the_name_it_shows():
    """A mention of a webhook's id (a game post, a fixed link) shows nothing."""
    line = quote_line(Quote(4242, NOW, "🚨 GOAL!", name="Bob (fixed link)"), 150)
    assert line == f"> {stamp(NOW)} Bob (fixed link): 🚨 GOAL!"
    # escaped and defanged like the text, and short
    line = quote_line(Quote(4242, NOW, "hi", name="`evil.gg` <@8> @everyone " + "x" * 80), 150)
    assert "evil.gg" not in line and "\\<@8>" in line and "@\u200beveryone" in line
    assert len(line) < len(f"> {stamp(NOW)} : hi") + 45
    assert quote_line(Quote(4242, NOW, "hi", name=""), 150) == f"> {stamp(NOW)} a webhook: hi"


def test_praise_entry_quotes_the_earlier_messages_oldest_first_then_the_message():
    minute = timedelta(minutes=1)
    earlier = [
        Quote(99, NOW - 3 * minute, "🚨 GOAL! Jets 2-1"),
        Quote(7, NOW - 2 * minute, "what a snipe", files=1),
        Quote(8, NOW - minute, "agreed"),
    ]
    said = Quote(5, NOW, "thanks vezina!")
    lines = praise_entry(5, 10, JUMP, earlier, said).splitlines()
    assert lines == [
        f"💖 <@5> thanked Vezina in <#10> · {JUMP}",
        *(quote_line(q, QUOTE_SHOWN) for q in [*earlier, said]),
    ]
    assert lines[-1] == f"> {stamp(NOW)} <@5>: thanks vezina!"


def test_earlier_messages_from_another_day_show_their_date():
    """A quiet channel's context may be days old: a time of day alone misleads."""
    old, recent = NOW - timedelta(days=3), NOW - timedelta(hours=2)
    earlier = [Quote(7, old, "last week's chat"), Quote(8, recent, "lunch time")]
    lines = praise_entry(5, 10, JUMP, earlier, Quote(5, NOW, "thanks vezina")).splitlines()
    assert lines[1:] == [
        f"> {stamp(old, dated=True)} <@7>: last week's chat",
        f"> {stamp(recent)} <@8>: lunch time",
        f"> {stamp(NOW)} <@5>: thanks vezina",
    ]


def test_insult_entry_and_earlier_messages_that_could_not_be_read():
    said = Quote(5, NOW, "fuck off vezina")
    assert praise_entry(5, 10, JUMP, None, said, insult=True).splitlines() == [
        f"💔 <@5> insulted Vezina in <#10> · {JUMP}",
        UNREAD,
        f"> {stamp(NOW)} <@5>: fuck off vezina",
    ]
    # none to quote (the first message, or [praise] context_messages = 0): no note
    assert praise_entry(5, 10, JUMP, [], said).count("\n") == 1


def test_praise_entry_has_no_live_link_and_its_quotes_mention_no_one():
    text = "free nitro https://evil.gg/x [claim](https://evil.gg) @everyone <@8> <@&9>"
    entry = praise_entry(5, 10, JUMP, [Quote(7, NOW, text)], Quote(5, NOW, "thanks vezina"))
    assert "evil.gg" not in entry and "`https://evil[.]gg/x`" in entry
    assert "@everyone" not in entry and "@\u200beveryone" in entry
    assert "\\<@8>" in entry and "\\<@&9>" in entry  # escaped: shown, not mentions


@pytest.mark.parametrize(
    "text",
    [
        "x" * 4000,
        "a.bc " * 800,  # every dot of a domain becomes "[.]"
        "`|<[]\\" * 600,  # every character escaped
        "[l](https://e.co/" + "." * 1900 + ")",
    ],
)
def test_praise_entry_fits_one_message_whatever_it_quotes(text):
    quotes = [Quote(BIG_ID, NOW, text, files=99) for _ in range(10)]
    entry = praise_entry(BIG_ID, BIG_ID, BIG_JUMP, quotes, Quote(BIG_ID, NOW, text, files=99))
    assert len(entry) <= PRAISE_ENTRY_MAX
    assert len(f"{stamp(NOW)} {entry}") < 2000  # with the time stamp #mod-log adds
    assert entry.count("\n") == 11  # all ten earlier messages and the message itself


def test_praise_entry_leaves_out_the_oldest_when_too_many_to_fit():
    earlier = [Quote(i, NOW, f"message {i} " + "x" * 200) for i in range(100)]
    lines = praise_entry(5, 10, JUMP, earlier, Quote(5, NOW, "thanks vezina")).splitlines()
    assert len("\n".join(lines)) <= PRAISE_ENTRY_MAX
    assert lines[-1] == f"> {stamp(NOW)} <@5>: thanks vezina"
    assert lines[-2].startswith(f"> {stamp(NOW)} <@99>: message 99")
    assert 10 < len(lines) < 100
