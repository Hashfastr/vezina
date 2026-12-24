"""Download attachments for moderation: the first bytes to sniff a file's real
type, and whole files kept as quarantine evidence.

Attachment URLs come from Discord (its CDN), not from members. Every request
is bounded in bytes and time; a failure or timeout gives None ("unknown"), so
moderation never waits on or crashes because of the CDN. Evidence is read
only up to the size kept: the quarantined message stays up until the
downloads end, so a bigger file isn't read through just to hash it.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from vezina.moderation.evidence import Download, sha256
from vezina.moderation.filetypes import HEAD_BYTES

log = logging.getLogger(__name__)
SNIFF_SECONDS = 5.0
# all evidence downloads of one quarantine together: its messages stay up meanwhile
EVIDENCE_SECONDS = 10.0


class AttachmentFetcher:
    """Owns an httpx client (created on first use, closed by `close`)."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=True, timeout=SNIFF_SECONDS)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _read(self, url: str, limit: int, headers: dict[str, str]) -> bytes:
        """The first `limit` bytes of `url` (all of it when shorter): reading
        stops there (a server ignoring Range sends the whole file)."""
        kept = bytearray()
        async with self.client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                kept += chunk[: limit - len(kept)]
                if len(kept) >= limit:
                    break
        return bytes(kept)

    async def head(self, url: str, size: int = HEAD_BYTES) -> bytes | None:
        """The first `size` bytes of `url`, or None (failed or slower than SNIFF_SECONDS)."""
        headers = {"Range": f"bytes=0-{size - 1}", "Accept-Encoding": "identity"}
        try:
            async with asyncio.timeout(SNIFF_SECONDS):
                return await self._read(url, size, headers)
        except (TimeoutError, httpx.HTTPError) as exc:
            log.info("could not sniff an attachment: %r", exc)
            return None

    async def download(self, name: str, url: str, size: int, keep: int) -> Download:
        """The whole file and its hash when it is at most `keep` bytes. A bigger
        one (by its `size` as Discord tells it, or as it streams) is never read
        through: listed by name and size only, too big, with no hash."""
        if size > keep:
            return Download(name, size, too_big=True)
        try:
            data = await self._read(url, keep + 1, {"Accept-Encoding": "identity"})
        except httpx.HTTPError as exc:
            log.info("could not download evidence %r: %r", name, exc)
            return Download(name, size)
        if len(data) > keep:
            return Download(name, size, too_big=True)
        return Download(name, len(data), sha256(data), data)

    async def download_all(
        self, files: list[tuple[str, str, int]], keep: int, seconds: float = EVIDENCE_SECONDS
    ) -> list[Download]:
        """Download (name, url, size) files at once; whatever isn't done within
        `seconds` is listed as not downloaded."""
        tasks = [asyncio.create_task(self.download(n, u, s, keep)) for n, u, s in files]
        if not tasks:
            return []
        done, pending = await asyncio.wait(tasks, timeout=seconds)
        for task in pending:
            task.cancel()
        return [
            t.result() if t in done and t.exception() is None else Download(name, size)
            for t, (name, _, size) in zip(tasks, files, strict=True)
        ]
