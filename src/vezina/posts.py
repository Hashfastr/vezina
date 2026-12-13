"""Editable markdown documents the bot posts as messages (/post).

A document is Discord markdown in `[posts] dir` (default content/): one file
per document. A line of just `---` starts a new message; a part longer than
Discord allows is split at blank lines (then lines). `<!-- ... -->` comments
are editor notes and never posted. Pure: the cog (cogs.posts) does Discord.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from vezina import names
from vezina.services.text import MESSAGE_MAX

# document name -> channel it is posted in
DOCUMENTS = {"announcement": names.ANNOUNCEMENTS, "rules": names.RULES, "exile": names.EXILE}
# documents /setup posts (or updates) by itself; the others wait for /post
AUTO_DOCUMENTS = ("exile",)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
BREAK = re.compile(r"^---\s*$", re.MULTILINE)
CHANNEL_REF = re.compile(r"\{#([a-z0-9_-]+)\}")


def link_channels(text: str, channel_id: Callable[[str], int | None]) -> str:
    """Replace each {#name} with a channel mention (by `channel_id(name)`)."""

    def sub(match: re.Match[str]) -> str:
        cid = channel_id(match[1])
        return f"<#{cid}>" if cid else f"#{match[1]}"

    return CHANNEL_REF.sub(sub, text)


def document_path(directory: str | Path, name: str) -> Path:
    return Path(directory) / f"{name}.md"


def split_document(text: str, limit: int = MESSAGE_MAX) -> list[str]:
    """The messages a document posts as, in order."""
    text = COMMENT.sub("", text)
    out: list[str] = []
    for part in BREAK.split(text):
        out += _fit(part.strip("\n").strip(), limit)
    return [m for m in out if m.strip()]


def _fit(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text] if text else []
    for sep in ("\n\n", "\n"):
        pieces = text.split(sep)
        if len(pieces) > 1:
            return _pack(pieces, sep, limit)
    return [text[i : i + limit] for i in range(0, len(text), limit)]


def _pack(pieces: list[str], sep: str, limit: int) -> list[str]:
    out: list[str] = []
    current = ""
    for piece in pieces:
        if len(piece) > limit:
            if current:
                out.append(current)
                current = ""
            out += _fit(piece, limit)
            continue
        joined = f"{current}{sep}{piece}" if current else piece
        if len(joined) > limit:
            out.append(current)
            current = piece
        else:
            current = joined
    if current:
        out.append(current)
    return [m.strip() for m in out if m.strip()]


def plan_edits(old_count: int, new: list[str]) -> tuple[int, int, int]:
    """(edit, send, delete): edit the first `edit` posted messages in place,
    send `send` more after them, delete the last `delete` old ones."""
    edit = min(old_count, len(new))
    return edit, len(new) - edit, old_count - edit
