"""What moderation reads in a Discord message, and whose message it is.

Scanned (`message_text`, `to_message_info`): a message's text, a forwarded
message's (its text, link buttons and text displays, and the embeds an app
wrote: not link previews), a poll's question and answers; its file names and
descriptions (alt text), which the moderation cog reads with the word lists
only (a file name isn't a link). A user-installed app's public reply (one the
server didn't install) is the message of the member whose app it is (who ran
the command, or whose app's message was clicked or answered with a form:
`app_reply_as_invoker`): their detectors, actions and reports, its embeds and
components (link buttons, text displays) scanned too; it never reaches the
link fixer. When that member isn't known (or not in the server), the clicker
stands in, reported only (LOW): they didn't write it (`judged`).
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

import discord

from vezina import names
from vezina.moderation import unmask
from vezina.moderation.clickable import clickable_urls
from vezina.moderation.detectors import MessageInfo, Severity, Verdict
from vezina.moderation.nested import with_nested_urls
from vezina.moderation.vt_skip import risky_file

USER_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)
# an app's reply to a slash command or context menu, or a follow-up
APP_REPLY_TYPES = (
    *USER_MESSAGE_TYPES,
    discord.MessageType.chat_input_command,
    discord.MessageType.context_menu_command,
)
# a report-only app reply's reasons end with this (`judged`)
CLICKED_APP_REPLY = "in a user app's reply to their click or form; whose app it is is unknown"


def message_files(message: discord.Message) -> list[Any]:
    """The message's attachments, a forwarded message's (in its snapshots) too."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    return [*message.attachments, *(a for s in snapshots for a in s.attachments)]


def describe_message(message: discord.Message) -> str:
    """A message in the log: its id, channel and author (ids only)."""
    return f"message {message.id} in channel {message.channel.id} by {message.author.id}"


def posted_at(message: discord.Message) -> datetime:
    """When `message` was posted as it reads now: its last edit, else its creation."""
    return getattr(message, "edited_at", None) or message.created_at


def in_game_channel(channel: Any) -> bool:
    """Whether `channel` (or a thread's parent) is in the Games category. A
    thread whose parent isn't cached isn't (Thread.category would raise)."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    category = getattr(channel, "category", None)
    return getattr(category, "name", None) == names.GAMES


def is_app_reply(message: discord.Message) -> bool:
    """Whether `message` answers an interaction (an app's reply): a member's own
    message never carries interaction metadata."""
    return getattr(message, "interaction_metadata", None) is not None


def app_user_id(metadata: Any) -> int | None:
    """The user whose user-installed app wrote a reply: the one who authorized
    it (Discord's authorizing_integration_owners, discord.py's
    `_integration_owners`), else, for a command, the one who ran it (only
    one's own install runs one). None when unknown: a click on (or a form
    sent from) an app's message triggers it, so `metadata.user` is the
    clicker, not necessarily the app's user."""
    owner = metadata._integration_owners.get(1)  # 1: installed to a user
    if owner is not None:
        return owner
    if metadata.type is discord.InteractionType.application_command:
        return metadata.user.id
    return None


def app_reply_as_invoker(message: discord.Message) -> discord.Message | None:
    """A user-installed app's reply in the server as a member's own message: a
    copy whose author is the member whose app wrote it (`app_user_id`: who ran
    the command, or whose app's message was clicked), so the detectors and
    actions treat it as theirs. When that member isn't known or not in the
    server, the clicker who made the app answer stands in, for a report only
    (`report_only_reply`). None for any other message, an app the server
    installed (vetted by its admins) or no cached member to stand for it."""
    metadata = getattr(message, "interaction_metadata", None)
    if metadata is None or message.guild is None or metadata.is_guild_integration():
        return None
    owner_id = app_user_id(metadata)
    poster = message.guild.get_member(owner_id) if owner_id is not None else None
    poster = poster or message.guild.get_member(metadata.user.id)
    if poster is None:
        return None
    reply = copy.copy(message)  # the cached message keeps the app as its author
    reply.author = poster
    return reply


def report_only_reply(message: discord.Message) -> bool:
    """Whether `message` is an app's reply standing as its clicker's
    (`app_reply_as_invoker`) only because the app's user is unknown: the
    clicker didn't write it, so it is reported, never acted on."""
    metadata = getattr(message, "interaction_metadata", None)
    return metadata is not None and message.author.id != app_user_id(metadata)


def capped(verdicts: Iterable[Verdict], severity: Severity, note: str = "") -> list[Verdict]:
    """`verdicts` at most `severity`, `note` after each reason."""
    return [
        replace(v, severity=min(v.severity, severity), reason=v.reason + note) for v in verdicts
    ]


def judged(message: discord.Message, verdicts: list[Verdict]) -> list[Verdict]:
    """`verdicts` as `message`'s author answers for them: an app's reply only
    blamed on its clicker (`report_only_reply`) is reported (LOW), never
    acted on (no timeout, quarantine or deletion)."""
    if not report_only_reply(message):
        return verdicts
    return capped(verdicts, Severity.LOW, f" ({CLICKED_APP_REPLY})")


def embed_text(embed: discord.Embed) -> list[str]:
    """The text and links an embed shows."""
    parts = [
        embed.title,
        embed.description,
        embed.url,
        embed.author.name,
        embed.author.url,
        embed.footer.text,
        *(text for field in embed.fields for text in (field.name, field.value)),
    ]
    return [p for p in parts if isinstance(p, str) and p]


def poll_text(message: discord.Message) -> list[str]:
    """A poll's question and answers (empty without a poll)."""
    poll = getattr(message, "poll", None)
    if poll is None:
        return []
    parts = [poll.question, *(answer.text for answer in poll.answers)]
    return [p for p in parts if isinstance(p, str) and p]


def components_text(components: Iterable[Any]) -> list[str]:
    """The links and text message components show: a link button's URL and a
    text display's content (components v2), in action rows, sections (their
    accessory too) and containers."""
    parts: list[str] = []
    for component in components:
        if isinstance(component, discord.Button) and component.url:
            parts.append(component.url)
        elif isinstance(component, discord.TextDisplay):
            parts.append(component.content)
        elif isinstance(component, discord.SectionComponent):
            parts += components_text([*component.children, component.accessory])
        elif isinstance(component, discord.ActionRow | discord.Container):
            parts += components_text(component.children)
    return [p for p in parts if isinstance(p, str) and p]


def authored_embeds(embeds: Iterable[discord.Embed]) -> list[str]:
    """The text of the embeds an app or webhook wrote (type "rich"), not link
    previews ("link", "article", "video", ...: Discord's, of the posted links)."""
    return [t for e in embeds if e.type == "rich" for t in embed_text(e)]


def message_text(message: discord.Message) -> str:
    """Everything the poster wrote: the content, a forwarded message's (in its
    snapshots: its text, its components and the embeds its app wrote), a poll's
    question and answers, and an app reply's embeds and components (an app
    writes them; a member's embeds are only previews of their links)."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    parts = [message.content]
    for snapshot in snapshots:
        parts += [snapshot.content, *authored_embeds(getattr(snapshot, "embeds", None) or ())]
        parts += components_text(getattr(snapshot, "components", None) or ())
    parts += poll_text(message)
    if is_app_reply(message):
        parts += [t for e in message.embeds for t in embed_text(e)]
        parts += components_text(getattr(message, "components", None) or ())
    return "\n".join(p for p in parts if p).strip("\n")


def to_message_info(message: discord.Message) -> MessageInfo:
    """The scanned view of a message: its text (`message_text`) and files, a
    forwarded message's too."""
    files = message_files(message)
    return MessageInfo(
        message_id=message.id,
        author_id=message.author.id,
        channel_id=message.channel.id,
        content=message_text(message),
        attachment_filenames=tuple(a.filename for a in files),
        created_at=message.created_at,
        account_created_at=message.author.created_at,
        in_game_channel=in_game_channel(message.channel),
    )


def risky_files_text(message: discord.Message) -> str:
    """The links of the message's uploaded files VirusTotal checks (a risky
    name: `vt_skip.risky_file`, e.g. a web page, PDF or Office document),
    signed as Discord serves them, one per line; images and videos left out."""
    links = [getattr(a, "url", None) for a in message_files(message)]
    return "\n".join(link for link in links if link and risky_file(link))


def clickable_links(message: discord.Message) -> list[str]:
    """The links a member can open in `message`: the clickable ones in its
    text and its risky uploaded files (`risky_files_text`, unsigned)."""
    content = to_message_info(message).content
    return [*clickable_urls(content), *unmask.extract_urls(risky_files_text(message))]


def carries_link(message: discord.Message, url: str) -> bool:
    """Whether `message`'s text (now: an edit may have taken it out) still
    has `url`, itself or nested in one of its links, or as one of its risky
    files, as `scan_links` sent it."""
    content = to_message_info(message).content
    links = [*unmask.extract_urls(content), *unmask.extract_urls(risky_files_text(message))]
    return url in with_nested_urls(links)
