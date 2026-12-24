"""Evidence kept when a member is quarantined. Pure (no Discord, no network).

The files a quarantined member posted are malware samples, and their CDN links
die with the deleted messages, so the cog downloads them first and they go into
a ZIP encrypted with the password "infected" (the malware-sample convention:
antivirus scanners and accidental double-clicks leave it alone). The ZIP uses
traditional PKWARE encryption ("ZipCrypto"), which the stdlib `zipfile`, 7-Zip,
unzip and every OS can open. It is weak crypto, and meant to be: the point is
to keep the files inert, not secret. Entry names stay readable.

The ZIP is capped at the guild's upload limit, and at ZIP_MAX_BYTES whatever
the limit (`zip_limit`): the cipher is pure Python, about 1 s per MiB holding
the GIL in its thread, so a boosted server's 50-100 MiB would slow the whole
bot for a minute or more. Files that don't fit are listed by name, size and
SHA-256 instead; one over the cap isn't even downloaded (that would keep the
quarantined message up), so it is listed without a hash. Links are never
posted live: every "." becomes "[.]" (`vezina.services.defang.defang_url`).
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vezina.services.defang import defang_url

PASSWORD = b"infected"
DIR_NAME = "evidence"
ZIP_MAX_BYTES = 10 * 1024 * 1024  # Discord's default upload limit: ~10 s of cipher at most
# bytes kept free under the upload limit (multipart overhead, rounding)
LIMIT_MARGIN = 4096
_LOCAL = struct.Struct("<4sHHHHHIIIHH")
_CENTRAL = struct.Struct("<4s6H3I5H2I")
_END = struct.Struct("<4s4H2IH")
_UTF8 = 0x0800
_ENCRYPTED = 0x0001
_DOS_DATE = (2026 - 1980) << 9 | 1 << 5 | 1  # fixed 2026-01-01 00:00 (times aren't evidence)


def _crc_table() -> list[int]:
    table = []
    for n in range(256):
        c = n
        for _ in range(8):
            c = (c >> 1) ^ 0xEDB88320 if c & 1 else c >> 1
        table.append(c)
    return table


_CRC = _crc_table()
# the keystream byte for each low half of key 2: ((t | 2) * ((t | 2) ^ 1)) >> 8
_KEYSTREAM = bytes(((t | 2) * ((t | 2) ^ 1) >> 8) & 0xFF for t in range(65536))


class ZipCrypto:
    """Traditional PKWARE stream cipher (APPNOTE.TXT section 6.1)."""

    def __init__(self, password: bytes) -> None:
        self.k0, self.k1, self.k2 = 0x12345678, 0x23456789, 0x34567890
        for byte in password:
            self._update(byte)

    def _update(self, byte: int) -> None:
        self.k0 = _CRC[(self.k0 ^ byte) & 0xFF] ^ (self.k0 >> 8)
        self.k1 = ((self.k1 + (self.k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        self.k2 = _CRC[(self.k2 ^ (self.k1 >> 24)) & 0xFF] ^ (self.k2 >> 8)

    def encrypt(self, data: bytes) -> bytes:
        """Encrypt `data`, advancing the keys. Inlined: this runs per byte, about
        1 s per MiB, so callers run big inputs in a thread."""
        crc, stream = _CRC, _KEYSTREAM
        k0, k1, k2 = self.k0, self.k1, self.k2
        out = bytearray(len(data))
        for i, byte in enumerate(data):
            out[i] = byte ^ stream[k2 & 0xFFFF]
            k0 = crc[(k0 ^ byte) & 0xFF] ^ (k0 >> 8)
            k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
            k2 = crc[(k2 ^ (k1 >> 24)) & 0xFF] ^ (k2 >> 8)
        self.k0, self.k1, self.k2 = k0, k1, k2
        return bytes(out)


@dataclass(frozen=True)
class _Entry:
    name: bytes
    method: int  # 0 stored, 8 deflated
    crc: int
    size: int
    data: bytes  # 12-byte encryption header + encrypted (compressed) bytes


def _entry(
    name: str,
    data: bytes,
    password: bytes,
    random: Callable[[int], bytes],
    budget: int | None = None,
) -> _Entry | None:
    """The encrypted entry, or None when it would take more than `budget` bytes
    (checked before encrypting: the pure-Python cipher is the slow part, about
    1 s per MiB, so a file that won't fit never costs that)."""
    crc = zlib.crc32(data)
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    deflated = packer.compress(data) + packer.flush()
    method, body = (8, deflated) if len(deflated) < len(data) else (0, data)
    encoded = name.encode()
    size = _LOCAL.size + _CENTRAL.size + 2 * len(encoded) + 12 + len(body)
    if budget is not None and size > budget:
        return None
    cipher = ZipCrypto(password)
    # the 12th header byte is the CRC's high byte: readers check it against the password
    header = cipher.encrypt(random(11) + bytes([crc >> 24]))
    return _Entry(encoded, method, crc, len(data), header + cipher.encrypt(body))


def _entry_size(entry: _Entry) -> int:
    """Bytes the entry takes in the archive: local header + data + central header."""
    return _LOCAL.size + _CENTRAL.size + 2 * len(entry.name) + len(entry.data)


def _archive(entries: Sequence[_Entry]) -> bytes:
    flags = _ENCRYPTED | _UTF8
    out, central = bytearray(), bytearray()
    for e in entries:
        offset = len(out)
        out += _LOCAL.pack(
            b"PK\x03\x04", 20, flags, e.method, 0, _DOS_DATE,
            e.crc, len(e.data), e.size, len(e.name), 0,
        )  # fmt: skip
        out += e.name + e.data
        central += _CENTRAL.pack(
            b"PK\x01\x02", 20, 20, flags, e.method, 0, _DOS_DATE,
            e.crc, len(e.data), e.size, len(e.name), 0, 0, 0, 0, 0, offset,
        )  # fmt: skip
        central += e.name
    end = _END.pack(b"PK\x05\x06", 0, 0, len(entries), len(entries), len(central), len(out), 0)
    return bytes(out + central + end)


def encrypted_zip(
    files: Iterable[tuple[str, bytes]],
    password: bytes = PASSWORD,
    random: Callable[[int], bytes] = os.urandom,
) -> bytes:
    """A ZIP of (name, bytes) pairs, every entry encrypted with `password`."""
    entries = [_entry(name, data, password, random) for name, data in files]
    return _archive([e for e in entries if e is not None])  # no budget: never None


@dataclass(frozen=True)
class Download:
    """One attachment as fetched for evidence."""

    name: str  # as posted
    size: int
    sha256: str = ""  # "" when it wasn't downloaded
    data: bytes | None = None  # None: not downloaded
    too_big: bool = False  # over the size kept: never downloaded, so no hash


@dataclass(frozen=True)
class FileRecord:
    name: str  # as posted
    size: int
    sha256: str  # "" when it couldn't be downloaded
    note: str = ""  # why it isn't in the ZIP


@dataclass(frozen=True)
class Evidence:
    zip_bytes: bytes | None  # None: no file fitted (or there were none)
    stored: tuple[FileRecord, ...]
    left_out: tuple[FileRecord, ...]
    links: tuple[str, ...] = field(default=())  # defanged


_UNSAFE_NAME = re.compile(r"[^\w.\- ]+")


def safe_name(index: int, name: str) -> str:
    """Entry name for the Nth file: numbered (names repeat: image.png), no
    directories or odd characters (a posted name is attacker-chosen)."""
    base = _UNSAFE_NAME.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
    return f"{index:02d}_{base[:100] or 'file'}"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def zip_limit(upload_limit: int) -> int:
    """The evidence ZIP's size cap: the guild's upload limit (so it can be
    posted), at most ZIP_MAX_BYTES (encrypting is slow). Files are downloaded
    only up to it."""
    return min(upload_limit, ZIP_MAX_BYTES)


def build_evidence(
    files: Sequence[Download],
    limit: int,
    links: Iterable[str] = (),
    random: Callable[[int], bytes] = os.urandom,
) -> Evidence:
    """Pack the downloaded files into one encrypted ZIP of at most `limit`
    bytes. Files are taken in order; one that doesn't fit is left out (and
    listed with its hash), later smaller ones may still fit."""
    budget = limit - LIMIT_MARGIN - _END.size
    entries: list[_Entry] = []
    stored: list[FileRecord] = []
    left_out: list[FileRecord] = []
    for index, file in enumerate(files, start=1):
        data = file.data
        if data is None:
            note = "too big" if file.too_big else "not downloaded"
            left_out.append(FileRecord(file.name, file.size, file.sha256, note))
            continue
        record = FileRecord(file.name, len(data), sha256(data))
        too_big = FileRecord(record.name, record.size, record.sha256, "too big")
        if len(data) > budget * 2:  # can't fit even deflated well: skip the work
            left_out.append(too_big)
            continue
        entry = _entry(safe_name(index, file.name), data, PASSWORD, random, budget)
        if entry is None:
            left_out.append(too_big)
            continue
        budget -= _entry_size(entry)
        entries.append(entry)
        stored.append(record)
    zip_bytes = _archive(entries) if entries else None
    return Evidence(zip_bytes, tuple(stored), tuple(left_out), tuple(map(defang_url, links)))


def _file_line(record: FileRecord) -> str:
    sha = record.sha256 or "unknown"
    note = f" ({record.note})" if record.note else ""
    return f"{record.name} {record.size} B sha256:{sha}{note}"


def _heading(report_id: int | None, evidence: Evidence, note: str = "") -> str:
    """The title (`note` after it) and, with a ZIP, how to open it."""
    title = f"Evidence for report #{report_id}" if report_id else "Evidence"
    lines = [f"**{title}**{note}"]
    if evidence.zip_bytes is not None:
        lines.append("Files in the ZIP, password `infected` (malware: open in a sandbox only).")
    return "\n".join(lines)


def _listing(evidence: Evidence) -> list[str]:
    """The file hashes and defanged links, a line each."""
    body = [*map(_file_line, evidence.stored)]
    if evidence.left_out:
        body += ["not in the ZIP:", *map(_file_line, evidence.left_out)]
    if evidence.links:
        body += ["links (defanged):", *evidence.links]
    return body


_FENCE = len("```\n\n```")


def _code(lines: list[str]) -> str:
    """`lines` in a code block a line can't close early."""
    return "```\n" + "\n".join(lines).replace("```", "'''") + "\n```"


def evidence_text(report_id: int | None, evidence: Evidence) -> str:
    """Plain text for #mod-reports: what was kept, file hashes, defanged links
    (in a code block, so Discord doesn't turn anything into a link)."""
    lines = [_heading(report_id, evidence)]
    if body := _listing(evidence):
        lines.append(_code(body))
    return "\n".join(lines)


def evidence_messages(
    report_id: int | None, evidence: Evidence, size: int, note: str = ""
) -> list[str]:
    """`evidence_text` (`note` after its title) as messages of at most `size`
    characters: the listing split between lines, each part in its own code
    block; a line too long for a message of its own is cut."""
    heading = _heading(report_id, evidence, note)
    messages: list[str] = []
    prefix, part, used = heading + "\n", [], 0  # used: "\n".join(part)'s length
    for line in _listing(evidence):
        line = line[: size - _FENCE]
        grown = used + (1 if part else 0) + len(line)
        if len(prefix) + _FENCE + grown > size:
            messages.append(prefix + _code(part) if part else heading)
            prefix, part, grown = "", [], len(line)
        part.append(line)
        used = grown
    if part:
        messages.append(prefix + _code(part))
    elif prefix:
        messages.append(heading)
    return messages


def evidence_dir(config: Any) -> Path | None:
    """evidence/ beside the database (like modlog.jsonl); None for an in-memory
    database (nothing on disk to sit beside)."""
    db_path = config.bot.db_path
    if not db_path or db_path == ":memory:":
        return None
    return Path(db_path).parent / DIR_NAME


def save(directory: Path, name: str, zip_bytes: bytes) -> Path:
    """Write the ZIP as `directory/name`, private to the bot's user (blocking)."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(zip_bytes)
    return path
