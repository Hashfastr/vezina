from datetime import UTC, datetime, timedelta

from vezina.modlog.format import (
    AuditInfo,
    audit_line,
    delete_line,
    join_line,
    leave_line,
    pack,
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


def test_stamp_is_a_discord_short_time():
    assert stamp(NOW) == f"<t:{int(NOW.timestamp())}:t>"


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
