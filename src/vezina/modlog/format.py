"""#mod-log lines: one short line per event, no embeds, easy to read on a phone.

Members are mentions (the log posts with no pings), so Discord shows their
current name; where they may be gone (left, banned) their username follows.
Pure: audit-log entries come in as `AuditInfo`, built by the cog; the messages
a praise entry quotes as `Quote`, built by cogs.praise.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from vezina.services.defang import defang_links
from vezina.services.text import MESSAGE_MAX, clip

CONTENT_MAX = 300  # characters of a deleted message shown
REASON_SHOWN = 120
NICK_SHOWN = 40  # Discord nicknames are at most 32 characters
QUOTE_SHOWN = 150  # characters of each message a praise entry quotes...
QUOTE_LEAST = 20  # ... at least: the oldest earlier messages are left out before that
DATED_AFTER = timedelta(hours=12)  # a quote this much older than the message shows its date
# a praise entry is one #mod-log message: room left for the time stamp it gets
PRAISE_ENTRY_MAX = MESSAGE_MAX - 100
NO_TEXT = "(no text)"
UNREAD = "> (the messages before it couldn't be read)"


def user(uid: int | None) -> str:
    return f"<@{uid}>" if uid else "someone"


def channel(cid: int | None) -> str:
    return f"<#{cid}>" if cid else "a channel"


def stamp(when: datetime, *, dated: bool = False) -> str:
    """Discord timestamp in each reader's time zone: a short time, or (`dated`)
    the date and time."""
    return f"<t:{int(when.timestamp())}:{'f' if dated else 't'}>"


def one_line(text: str, limit: int) -> str:
    return clip(" ".join(text.split()), limit)


def span(delta: timedelta) -> str:
    """Compact duration: '45s', '10m', '3h', '2d', '1y'."""
    seconds = max(0, round(delta.total_seconds()))
    for unit, size in (("y", 365 * 86400), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _reason(reason: str | None) -> str:
    return f" — {one_line(reason, REASON_SHOWN)}" if reason else ""


def join_line(
    uid: int, name: str, account_created: datetime, now: datetime, new_account_days: int
) -> str:
    age = now - account_created
    new = " 🆕" if age < timedelta(days=new_account_days) else ""
    return f"📥 {user(uid)} `{name}` joined · account {span(age)}{new}"


def leave_line(uid: int, name: str) -> str:
    return f"📤 {user(uid)} `{name}` left"


def files_note(files: int) -> str:
    """'+1 file', '+3 files'; '' for none."""
    return f"+{files} file{'s' if files != 1 else ''}" if files else ""


def delete_line(author_id: int, channel_id: int, content: str, files: int = 0) -> str:
    """The deleted text is shown with its links defanged: it may be the phishing
    link the message was removed for."""
    text = defang_links(one_line(content, CONTENT_MAX)) if content else ""
    extra = f" {files_note(files)}" if files else ""
    body = f": {text}" if text else ""
    return f"🗑️ {user(author_id)} in {channel(channel_id)}{body}{extra}"


def pack(lines: Iterable[str], limit: int = MESSAGE_MAX) -> list[str]:
    """Join lines into as few messages of at most `limit` characters as possible."""
    out: list[str] = []
    current = ""
    for line in lines:
        line = clip(line, limit)
        if current and len(current) + 1 + len(line) > limit:
            out.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        out.append(current)
    return out


# --- Audit log ----------------------------------------------------------------


@dataclass(frozen=True)
class AuditInfo:
    """What a Discord audit-log entry says, as plain data.

    changes: Discord's raw list of {"key", "old_value", "new_value"}.
    """

    action: str
    user_id: int | None = None
    target_id: int | None = None
    reason: str | None = None
    changes: list[dict[str, Any]] = field(default_factory=list)
    channel_id: int | None = None  # from the entry's extra (message deletes, moves, AutoMod)
    count: int | None = None
    rule: str | None = None  # AutoMod rule name


def change(changes: list[dict[str, Any]], key: str) -> tuple[bool, Any, Any]:
    """(present, old, new) of one changed key."""
    for c in changes:
        if c.get("key") == key:
            return True, c.get("old_value"), c.get("new_value")
    return False, None, None


def role_names(changes: list[dict[str, Any]], key: str, private: set[str]) -> list[str]:
    _, _, new = change(changes, key)
    return [r.get("name", "?") for r in new or () if r.get("name") not in private]


def without_private_roles(changes: list[dict[str, Any]], private: set[str]) -> list[dict]:
    """Changes minus the private (age, gender) roles added or removed."""
    out = []
    for c in changes:
        if c.get("key") in ("$add", "$remove"):
            kept = [r for r in c.get("new_value") or () if r.get("name") not in private]
            if not kept:
                continue
            c = {**c, "new_value": kept}
        out.append(c)
    return out


BOT_SILENT_PREFIXES = ("channel_", "overwrite_", "role_", "webhook_", "emoji_", "thread_")
BOT_SILENT = frozenset({"member_role_update", "message_delete", "message_pin", "message_unpin"})


def audit_line(info: AuditInfo, bot_id: int | None, private: set[str], now: datetime) -> str | None:
    """The #mod-log line for an audit-log entry, or None (journal only).

    The bot's own housekeeping (channels, overwrites, roles, webhooks, the role
    changes of onboarding and team picks, deleting messages it already logged)
    is left out; its timeouts, bans and kicks are moderation and are shown."""
    a = info.action
    by_bot = info.user_id is not None and info.user_id == bot_id
    if by_bot and (a in BOT_SILENT or a.startswith(BOT_SILENT_PREFIXES)):
        return None
    actor, target, why = user(info.user_id), user(info.target_id), _reason(info.reason)
    if a == "ban":
        return f"🔨 {actor} banned {target}{why}"
    if a == "unban":
        return f"♻️ {actor} unbanned {target}{why}"
    if a == "kick":
        return f"👢 {actor} kicked {target}{why}"
    if a == "member_update":
        return _member_update(info, actor, target, why, now)
    if a == "member_role_update":
        added = role_names(info.changes, "$add", private)
        removed = role_names(info.changes, "$remove", private)
        if not added and not removed:
            return None
        parts = [*(f"+{r}" for r in added), *(f"-{r}" for r in removed)]
        return f"🏷️ {actor} roles of {target}: {' '.join(parts)}{why}"
    if a == "message_delete":
        n = info.count or 1
        return f"🗑️ {actor} deleted {n} msg by {target} in {channel(info.channel_id)}{why}"
    if a == "message_bulk_delete":
        return f"🧹 {actor} purged {info.count or '?'} messages in {channel(info.target_id)}{why}"
    if a == "member_disconnect":
        return f"🔌 {actor} disconnected {info.count or 1} from voice{why}"
    if a == "member_move":
        return f"🔀 {actor} moved {info.count or 1} to {channel(info.channel_id)}{why}"
    if a.startswith("automod_"):
        verb = {"automod_block_message": "blocked", "automod_flag_message": "flagged"}.get(
            a, "timed out"
        )
        rule = f" ({info.rule})" if info.rule else ""
        return f"🤖 AutoMod {verb} {target} in {channel(info.channel_id)}{rule}"
    return _structure(info, actor, why)


def _member_update(info: AuditInfo, actor: str, target: str, why: str, now: datetime) -> str | None:
    lines = []
    present, _, until = change(info.changes, "communication_disabled_until")
    if present and until:
        try:
            left = span(datetime.fromisoformat(until) - now)
        except (TypeError, ValueError):
            left = "?"
        lines.append(f"🔇 {actor} timed out {target} for {left}{why}")
    elif present:
        lines.append(f"🔊 {actor} lifted the timeout of {target}{why}")
    present, old, new = change(info.changes, "nick")
    if present and info.user_id != info.target_id:  # members renaming themselves: journal only
        lines.append(f"✏️ {actor} renamed {target}: {_nick(old)} → {_nick(new)}")
    return "\n".join(lines) or None


def _nick(nick: str | None) -> str:
    """A nickname in a rename line: spoilered with its links defanged, like a
    report excerpt, as it may be the slur or masked link the bot just reset."""
    return f"||{defang_links(one_line(nick, NICK_SHOWN))}||" if nick else "—"


def _structure(info: AuditInfo, actor: str, why: str) -> str | None:
    """Channel, permission and role changes (members' own, the bot's are skipped)."""
    a = info.action
    present, old, new = change(info.changes, "name")
    name = (new or old) if present else None
    verbs = {"create": "created", "delete": "deleted", "update": "edited"}
    kind, _, op = a.rpartition("_")
    if kind == "channel" and op in verbs:
        what = f"#{name}" if name and op != "update" else channel(info.target_id)
        return f"📁 {actor} {verbs[op]} {what}{why}"
    if kind == "overwrite" and op in verbs:
        return f"🔐 {actor} changed permissions in {channel(info.target_id)}{why}"
    if kind == "role" and op in verbs:
        what = f"@{name}" if name else f"<@&{info.target_id}>"
        return f"🎭 {actor} {verbs[op]} role {what}{why}"
    return None


# --- Passive praise (cogs.praise) ------------------------------------------------


@dataclass(frozen=True)
class Quote:
    """A message a praise entry quotes: its author, when, its text and files.
    `name`: the name a webhook's post shows (a game post, a fixed link), shown
    instead of a mention of the webhook, which Discord can't resolve."""

    author_id: int
    at: datetime
    text: str
    files: int = 0
    name: str | None = None


def excerpt(text: str, limit: int) -> str:
    """`text` on one line with its links defanged, in at most `limit`
    characters: cut shorter first where defanging lengthens it (a link's
    dots become "[.]")."""
    cut = limit
    shown = defang_links(one_line(text, cut))
    while len(shown) > limit and cut > 1:
        cut = max(1, min(cut - 1, cut * limit // len(shown)))
        shown = defang_links(one_line(text, cut))
    return shown if len(shown) <= limit else ""


def _quote_head(quote: Quote, *, dated: bool = False) -> str:
    if quote.name is None:
        who = user(quote.author_id)
    else:
        who = excerpt(quote.name, NICK_SHOWN) or "a webhook"
    return f"> {stamp(quote.at, dated=dated)} {who}: "


def quote_line(quote: Quote, limit: int, *, dated: bool = False) -> str:
    """'> <t:…:t> <@author>: text +2 files' (a quote block line; `dated`:
    with the date), the text in at most `limit` characters (`excerpt`)."""
    body = " ".join(p for p in (excerpt(quote.text, limit), files_note(quote.files)) if p)
    return _quote_head(quote, dated=dated) + (body or NO_TEXT)


def praise_entry(
    member_id: int,
    channel_id: int,
    jump_url: str,
    earlier: Sequence[Quote] | None,
    said: Quote,
    *,
    insult: bool = False,
) -> str:
    """#mod-log's entry for thanks (`insult`: an insult) aimed at Vezina: who,
    where and a jump link, then the messages before it, oldest first (None:
    they couldn't be read; dated when DATED_AFTER older than the message), and
    the message itself last, a `quote_line` each. The whole fits
    PRAISE_ENTRY_MAX: the texts share what the rest leaves, at most QUOTE_SHOWN
    each, and the oldest earlier messages are left out while a share would be
    under QUOTE_LEAST."""
    icon, verb = ("💔", "insulted") if insult else ("💖", "thanked")
    lines = [f"{icon} {user(member_id)} {verb} Vezina in {channel(channel_id)} · {jump_url}"]
    if earlier is None:
        lines.append(UNREAD)
    quotes = [*(earlier or ()), said]

    def dated(quote: Quote) -> bool:
        return said.at - quote.at >= DATED_AFTER

    while True:
        used = sum(len(line) + 1 for line in lines)
        # each quote's line but its text: the head, and " +N files"
        used += sum(
            len(_quote_head(q, dated=dated(q))) + len(files_note(q.files)) + 2 for q in quotes
        )
        share = (PRAISE_ENTRY_MAX - used) // len(quotes)
        if share >= QUOTE_LEAST or len(quotes) == 1:
            break
        quotes.pop(0)
    lines += [quote_line(q, min(share, QUOTE_SHOWN), dated=dated(q)) for q in quotes]
    return clip("\n".join(lines), PRAISE_ENTRY_MAX)
