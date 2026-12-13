"""Download attachments for moderation: the first bytes to sniff a file's real
type, and whole files kept as quarantine evidence.

Attachment URLs come from Discord (its CDN), not from members. Every request
is bounded in bytes and time; a failure or timeout gives None ("unknown"), so
moderation never waits on or crashes because of the CDN.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging

import httpx

from vezina.moderation.evidence import Download
from vezina.moderation.filetypes import HEAD_BYTES

log = logging.getLogger(__name__)
SNIFF_SECONDS = 5.0
EVIDENCE_SECONDS = 30.0  # all evidence downloads of one quarantine together
HASH_MAX_BYTES = 100 * 1024 * 1024  # bigger files are listed without a hash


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

    async def _read(
        self, url: str, limit: int, headers: dict[str, str], *, whole: bool
    ) -> tuple[bytes, int, str]:
        """(first `limit` bytes, bytes read, sha256 of the bytes read) of `url`.
        `whole`: read to the end (at most HASH_MAX_BYTES) for the hash; else stop
        at `limit` (a server ignoring Range sends the whole file)."""
        kept, total, digest = bytearray(), 0, hashlib.sha256()
        async with self.client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > HASH_MAX_BYTES:
                    raise ValueError("too big to hash")
                digest.update(chunk)
                if len(kept) < limit:
                    kept += chunk[: limit - len(kept)]
                if not whole and len(kept) >= limit:
                    break
        return bytes(kept), total, digest.hexdigest()

    async def head(self, url: str, size: int = HEAD_BYTES) -> bytes | None:
        """The first `size` bytes of `url`, or None (failed or slower than SNIFF_SECONDS)."""
        headers = {"Range": f"bytes=0-{size - 1}", "Accept-Encoding": "identity"}
        try:
            async with asyncio.timeout(SNIFF_SECONDS):
                data, _, _ = await self._read(url, size, headers, whole=False)
        except (TimeoutError, httpx.HTTPError, ValueError) as exc:
            log.info("could not sniff an attachment: %r", exc)
            return None
        return data[:size]

    async def download(self, name: str, url: str, size: int, keep: int) -> Download:
        """The whole file, hashed; its bytes kept only if at most `keep` bytes."""
        try:
            data, total, sha = await self._read(
                url, keep, {"Accept-Encoding": "identity"}, whole=True
            )
        except (httpx.HTTPError, ValueError) as exc:
            log.info("could not download evidence %r: %r", name, exc)
            return Download(name, size)
        return Download(name, total, sha, data if total <= keep else None)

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
