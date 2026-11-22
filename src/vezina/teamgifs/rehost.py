"""Keep a copy of each approved team GIF.

An approved link stays under the control of whoever hosts it: they could serve
a clean GIF while moderators look, then swap in shock content that every later
goal post (seen by minors too) would show. So on approval the file is
downloaded once (through the SSRF-safe fetcher), checked to really be an
image/video, and stored locally; live posts upload that copy.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from vezina.feeds import safe_http

GIF_DIR = Path("data/team_gifs")
MAX_BYTES = 8 * 1024 * 1024  # stays under Discord's attachment limit
# leading bytes -> file extension
SIGNATURES = ((b"GIF87a", ".gif"), (b"GIF89a", ".gif"), (b"\x89PNG\r\n\x1a\n", ".png"))


class NotMedia(Exception):
    """The link didn't yield a GIF/PNG/WebP/MP4 file."""


def media_extension(data: bytes) -> str | None:
    """File extension for GIF, PNG, WebP or MP4 bytes, else None."""
    for magic, ext in SIGNATURES:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp":
        return ".mp4"
    return None


async def download(http: httpx.AsyncClient, url: str, stem: str, directory: Path = GIF_DIR) -> Path:
    """Fetch `url` and save it as `<directory>/<stem><ext>`. Raises httpx errors
    (unsafe target, too large, HTTP failure), TimeoutError, or NotMedia."""
    fetched = await safe_http.safe_get(http, url, max_bytes=MAX_BYTES)
    ext = media_extension(fetched.content)
    if ext is None:
        raise NotMedia("that link isn't a GIF, PNG, WebP or MP4 file")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stem}{ext}"
    path.write_bytes(fetched.content)
    return path
