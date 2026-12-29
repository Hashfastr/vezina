"""/report: a member reports another member to the moderators in #mod-reports.

The report names who reported whom, the channel it was sent from with a jump
link to the latest message there, and the reporter's message, defanged (no
link, mention or markdown link left live) with bet link tokens hidden. It is
not stored in `mod_reports` and has no buttons: that table is purged by the
reported member's id, so the reporter's would outlive the privacy retention.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import discord

from vezina.services.defang import defang_links
from vezina.services.text import EMBED_DESCRIPTION_MAX, clip

REPORT_LIMIT = 3  # reports per member within REPORT_WINDOW
REPORT_WINDOW = timedelta(minutes=10)
TEXT_MAX = 1000  # the command's message option, in characters
TITLE = "📣 Member report"
NO_MESSAGE = "(no message)"
SENT = "Your report was sent to the moderators. Only they can see it."
FAILED = "Sorry, that report couldn't be delivered. Please try again later."
REPORTED_SELF = "You can't report yourself."
REPORTED_BOT = "You can't report the bot. To tell the moderators about it, use `/feedback`."


def refusal(reporter_id: int, reported_id: int, bot_id: int | None) -> str | None:
    """Why this report is refused (yourself, the bot), or None."""
    if reported_id == reporter_id:
        return REPORTED_SELF
    if reported_id == bot_id:
        return REPORTED_BOT
    return None


def too_many_text(wait: timedelta) -> str:
    """The reply to a member over REPORT_LIMIT, with how long until the next."""
    minutes = max(1, round(wait.total_seconds() / 60))
    window = round(REPORT_WINDOW.total_seconds() / 60)
    return (
        f"You can send {REPORT_LIMIT} reports every {window} minutes. "
        f"You can send another in {minutes} min."
    )


def latest_message_url(channel: Any) -> str:
    """A jump link to the latest message in `channel` (as the gateway last
    told it, no request), else to the channel itself."""
    last_id = getattr(channel, "last_message_id", None)
    if last_id:
        return channel.get_partial_message(last_id).jump_url
    return channel.jump_url


def quoted_message(text: str | None) -> str:
    """The reporter's message quoted line by line and defanged, or NO_MESSAGE."""
    if not text or not text.strip():
        return NO_MESSAGE
    lines = defang_links(text.strip(), code=False).splitlines()
    return "\n".join(f"> {line}" if line.strip() else ">" for line in lines)


def member_report_embed(
    reporter: Any, reported: Any, channel_mention: str, jump_url: str, text: str | None
) -> discord.Embed:
    """The #mod-reports embed: the message as the description, then who
    reported whom and where. `text` is shown as given (tokens already hidden)."""
    embed = discord.Embed(
        title=TITLE,
        description=clip(quoted_message(text), EMBED_DESCRIPTION_MAX),
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Reported", value=f"{reported.mention} (`{reported.id}`)", inline=False)
    embed.add_field(name="By", value=f"{reporter.mention} (`{reporter.id}`)", inline=False)
    embed.add_field(
        name="Channel", value=f"{channel_mention} - [latest message]({jump_url})", inline=False
    )
    return embed
