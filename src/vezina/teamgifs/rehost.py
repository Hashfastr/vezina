"""Keep a copy of each team GIF moderators approve.

A link stays under the control of whoever hosts it: they could serve a clean
GIF to Discord's preview while moderators look and different bytes to anyone
else (or swap the file later), and every later goal post (seen by minors too)
would show it. So the file is downloaded once, when it is proposed (through
the SSRF-safe fetcher), checked to really be an image/video, kept as a pending
file keyed by the proposal id and attached to the approval message: moderators
review those exact bytes, and approval renames that same file into place.
Live posts upload the stored copy.

Files are written under a temporary name and renamed, so a reader never sees
a half-written file and a stored copy is never overwritten in place.
"""

from __future__ import annotations

import secrets
from pathlib import Path

import httpx

from vezina.feeds import safe_http

GIF_DIR = Path("data/team_gifs")
PENDING = "pending"  # subdirectory of GIF_DIR for proposals awaiting a decision
MAX_BYTES = 8 * 1024 * 1024  # a stored GIF: stays under Discord's attachment limit
MAX_INPUT_BYTES = 25 * 1024 * 1024  # a proposed file, before conversion shrinks it
# leading bytes -> file extension
SIGNATURES = ((b"GIF87a", ".gif"), (b"GIF89a", ".gif"), (b"\x89PNG\r\n\x1a\n", ".png"))
# ISO-BMFF major brands that are MP4 video (HEIC, QuickTime, 3GP... are not)
MP4_BRANDS = frozenset(
    {b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"dash"}
)


class NotMedia(Exception):
    """The link didn't yield a GIF/PNG/WebP/MP4 file."""


def media_extension(data: bytes) -> str | None:
    """File extension for GIF, PNG, WebP or MP4 bytes, else None."""
    for magic, ext in SIGNATURES:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp" and data[8:12] in MP4_BRANDS:
        return ".mp4"
    return None


def gif_dir() -> Path:
    return GIF_DIR  # read at call time so tests can point it elsewhere


def pending_dir() -> Path:
    return gif_dir() / PENDING


def _write(path: Path, data: bytes) -> Path:
    """Write `data` to `path` via a unique temporary file and a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.part-{secrets.token_hex(4)}")
    try:
        tmp.write_bytes(data)
        return tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


async def fetch(http: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
    """Download `url`: (bytes, extension). Raises httpx errors (unsafe target,
    too large, HTTP failure), TimeoutError, or NotMedia."""
    fetched = await safe_http.safe_get(http, url, max_bytes=MAX_INPUT_BYTES)
    ext = media_extension(fetched.content)
    if ext is None:
        raise NotMedia("that link isn't a GIF, PNG, WebP or MP4 file")
    return fetched.content, ext


def save_stored(stem: str, data: bytes, ext: str) -> Path:
    """Save a team GIF as `<GIF_DIR>/<stem><ext>`."""
    return _write(gif_dir() / f"{stem}{ext}", data)


def save_pending(proposal_id: int, data: bytes, ext: str) -> Path:
    """Keep a proposal's downloaded bytes until it is decided."""
    return _write(pending_dir() / f"{proposal_id}{ext}", data)


def pending_file(proposal_id: int) -> Path | None:
    """The pending file of a proposal, if there is one."""
    directory = pending_dir()
    if not directory.is_dir():
        return None
    return next((p for p in directory.glob(f"{proposal_id}.*") if is_pending_name(p)), None)


def is_pending_name(path: Path) -> bool:
    """`<id><ext>`, not a temporary `.part-` file."""
    return path.stem.isdigit() and ".part-" not in path.name


def discard_pending(proposal_id: int) -> None:
    if (path := pending_file(proposal_id)) is not None:
        path.unlink(missing_ok=True)


def promote(pending: Path, stem: str) -> Path:
    """Move an approved proposal's pending file to `<GIF_DIR>/<stem><ext>`."""
    return pending.replace(gif_dir() / f"{stem}{pending.suffix}")


def is_stored(gif: str) -> bool:
    """A stored copy: a file directly in GIF_DIR (not a link, a built-in GIF or
    a pending file)."""
    path = Path(gif)
    try:
        return path.resolve().parent == gif_dir().resolve() and path.is_file()
    except (OSError, ValueError):
        return False


def remove_stored(gif: str) -> bool:
    """Delete a stored copy that is no longer used (only `is_stored` files)."""
    if not is_stored(gif):
        return False
    Path(gif).unlink(missing_ok=True)
    return True
