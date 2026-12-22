"""A GIF is either a URL or a local file path; local files are uploaded.

`media` turns one into what an embed needs: the image URL, plus the file to
attach when the image is `attachment://<name>`. A local file that has gone
missing (e.g. an approved copy deleted from disk) falls back to the built-in
default GIF instead of failing the post.
"""

from __future__ import annotations

import logging
from pathlib import Path

import discord

from vezina.games.events import DEFAULT_GIFS, GOAL

log = logging.getLogger(__name__)
DEFAULT_GIF = DEFAULT_GIFS[GOAL]


def default_for(event_key: str) -> str:
    """The built-in GIF a missing local file of this event falls back to (the
    goal GIF for events without their own)."""
    return DEFAULT_GIFS.get(event_key, DEFAULT_GIF)


def is_url(gif: str) -> bool:
    return gif.startswith(("https://", "http://"))


def media(
    gif: str | None, fallback: str | None = DEFAULT_GIF
) -> tuple[str | None, discord.File | None]:
    """(embed image URL, file to attach) for a GIF URL, local path or None.
    A missing local file is replaced by `fallback` (no image if that's missing too)."""
    if not gif or is_url(gif):
        return gif, None
    if not Path(gif).is_file():
        log.warning("GIF file %s is missing; using the default", gif)
        return media(fallback, None) if fallback and fallback != gif else (None, None)
    name = Path(gif).name
    return f"attachment://{name}", discord.File(gif, filename=name)


def label(gif: str) -> str:
    """How a GIF is shown in text: URLs as-is, local files by name (approved team
    GIFs are stored copies, the rest ship with the bot)."""
    if is_url(gif):
        return gif
    kind = "approved copy" if "team_gifs" in Path(gif).parts else "built-in"
    return f"{Path(gif).name} ({kind})"
