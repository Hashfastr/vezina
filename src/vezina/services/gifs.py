"""A GIF is either a URL or a local file path; local files are uploaded.

`media` turns one into what an embed needs: the image URL, plus the file to
attach when the image is `attachment://<name>`.
"""

from __future__ import annotations

from pathlib import Path

import discord


def is_url(gif: str) -> bool:
    return gif.startswith(("https://", "http://"))


def media(gif: str | None) -> tuple[str | None, discord.File | None]:
    """(embed image URL, file to attach) for a GIF URL, local path or None."""
    if not gif or is_url(gif):
        return gif, None
    name = Path(gif).name
    return f"attachment://{name}", discord.File(gif, filename=name)


def label(gif: str) -> str:
    """How a GIF is shown in text: URLs as-is, built-in files by name."""
    return gif if is_url(gif) else f"{Path(gif).name} (built-in)"
