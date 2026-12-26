"""Moderator reports: the embed posted to #mod-reports and the `mod_reports` rows.

Message text is shown only as a short excerpt hidden behind a spoiler, and the
matched word-list term in a reason is spoilered too, so moderators are not
confronted with slurs when they open the channel.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

import discord

from vezina.db import Database, utcnow
from vezina.moderation.actions import Response
from vezina.moderation.detectors import Severity, Verdict
from vezina.services.defang import defang_links
from vezina.services.text import EMBED_FIELD_MAX, clip

EXCERPT_CHARS = 200
HANDLED_FIELD = "Handled"
# Detectors whose reason quotes the offending word.
WORD_DETECTORS = frozenset({"severe_word", "report_word", "pg13_word", "excess_cussing"})

OPEN = "open"
# Status stored when a moderator presses a report button, by button action.
STATUS_BY_ACTION = {
    "unmute": "unmuted",
    "keep": "kept_muted",
    "mute": "muted",
    "dismiss": "dismissed",
    "ban": "banned",
}
STATUS_TEXT = {
    "unmuted": "Unmuted",
    "kept_muted": "Kept muted",
    "muted": "Muted",
    "dismissed": "Dismissed",
    "banned": "Banned",
}


def excerpt(content: str, limit: int = EXCERPT_CHARS) -> str:
    """At most `limit` characters of `content`, links defanged and markdown escaped
    (no masked link, mention or "||"), inside a spoiler that can't be closed early."""
    if not content.strip():
        return "(no text)"
    return "||" + defang_links(clip(content, limit)) + "||"


def _reason_line(verdict: Verdict) -> str:
    reason = excerpt(verdict.reason) if verdict.detector in WORD_DETECTORS else verdict.reason
    return f"- `{verdict.detector}`: {reason}"


def _action_text(response: Response) -> str:
    if response.severity is Severity.LOW:
        return "Reported only (no timeout)."
    parts = []
    if response.quarantine:
        parts.append("Quarantined: muted until a moderator acts.")
    elif response.should_timeout:
        parts.append(f"Timed out for {response.timeout_minutes} min.")
    if response.delete_ids:
        parts.append(f"Deleted {len(response.delete_ids)} message(s).")
    if response.warn:
        parts.append("Member warned.")
    return " ".join(parts) or "No action."


TITLES = {
    Severity.SECURITY: "🚨 SECURITY: member quarantined",
    Severity.HIGH: "Member muted: needs a moderator",
    Severity.WARN: "Message removed, member warned",
    Severity.LOW: "Message flagged for review",
}
COLORS = {
    Severity.SECURITY: discord.Color.dark_red,
    Severity.HIGH: discord.Color.red,
    Severity.WARN: discord.Color.gold,
    Severity.LOW: discord.Color.orange,
}


def report_embed(
    member: Any,
    verdicts: Sequence[Verdict],
    response: Response,
    jump_url: str,
    content_excerpt: str,
    *,
    report_id: int | None = None,
) -> discord.Embed:
    """Embed describing one incident. `content_excerpt` is the raw message text;
    it is truncated and spoilered here."""
    severity = response.severity or Severity.LOW
    embed = discord.Embed(
        title=TITLES[severity],
        description=f"{member.mention} (`{member.id}`) - [jump to message]({jump_url})",
        color=COLORS[severity](),
        timestamp=discord.utils.utcnow(),
    )
    reasons = "\n".join(_reason_line(v) for v in verdicts) or "-"
    embed.add_field(name="Detected", value=clip(reasons, EMBED_FIELD_MAX), inline=False)
    embed.add_field(name="Action", value=_action_text(response), inline=False)
    embed.add_field(name="Message", value=excerpt(content_excerpt), inline=False)
    if report_id is not None:
        embed.set_footer(text=f"Report #{report_id}")
    return embed


def handled_embed(embed: discord.Embed, status: str, moderator: Any) -> discord.Embed:
    """Copy of a report embed recording who handled it and how."""
    handled = copy.deepcopy(embed)  # Embed.copy() shares the fields list
    handled.color = discord.Color.green()
    value = f"{STATUS_TEXT.get(status, status)} by {moderator.mention}"
    for index, field in enumerate(handled.fields):
        if field.name == HANDLED_FIELD:
            handled.set_field_at(index, name=HANDLED_FIELD, value=value, inline=False)
            return handled
    handled.add_field(name=HANDLED_FIELD, value=value, inline=False)
    return handled


async def create_report(
    db: Database, user_id: int, severity: Severity, reason: str, message_id: int | None
) -> int:
    """Insert an open report and return its id."""
    return await db.execute(
        "INSERT INTO mod_reports (user_id, severity, reason, message_id, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, severity.name.lower(), reason, message_id, OPEN, utcnow()),
    )


async def claim(db: Database, report_id: int, status: str) -> bool:
    """Move an open report to `status`; False if it was already handled (another
    moderator's click won) or doesn't exist."""
    sql = "UPDATE mod_reports SET status = ? WHERE id = ? AND status = 'open'"
    return await db.execute_count(sql, (status, report_id)) > 0


async def set_status(db: Database, report_id: int, status: str) -> bool:
    """Set a report's status unconditionally (e.g. back to open when the claimed
    action failed); False if no such report."""
    sql = "UPDATE mod_reports SET status = ? WHERE id = ?"
    return await db.execute_count(sql, (status, report_id)) > 0
