import bz2
import gzip
import io
import lzma
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from vezina.moderation.filetypes import (
    ARCHIVE_KINDS,
    EXECUTABLE_KINDS,
    HEAD_BYTES,
    dangerous_kind,
    extensions,
    is_dangerous_name,
    sniff,
)


def zip_of(*names: str, first_stored: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, name in enumerate(names):
            data = first_stored if i == 0 and first_stored else b"x" * 50
            compress = zipfile.ZIP_STORED if i == 0 and first_stored else zipfile.ZIP_DEFLATED
            zf.writestr(name, data, compress_type=compress)
    return buf.getvalue()


def tar_of() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))
    return buf.getvalue()


def pe() -> bytes:
    head = bytearray(b"MZ" + bytes(0x3A) + struct.pack("<I", 0x80) + bytes(0x40))
    return bytes(head) + b"PE\x00\x00" + bytes(200)


def ole(clsid: bytes) -> bytes:
    """Minimal OLE header (512-byte sectors, directory in sector 1)."""
    header = bytearray(512)
    header[:8] = bytes.fromhex("d0cf11e0a1b11ae1")
    struct.pack_into("<H", header, 0x1E, 9)
    struct.pack_into("<I", header, 0x30, 1)
    sector0, root = bytes(512), bytearray(128)
    root[0x50:0x60] = clsid
    return bytes(header) + sector0 + bytes(root)


MSI_CLSID = bytes.fromhex("84100c0000000000c000000000000046")
WORD_CLSID = bytes.fromhex("0609020000000000c000000000000046")
ISO = bytes(0x8001) + b"CD001" + bytes(100)
LNK = bytes.fromhex("4c0000000114020000000000c000000000000046") + bytes(60)


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (pe(), "pe"),
        (b"MZ" + bytes(100), "dos_exe"),
        (b"\x7fELF\x02\x01\x01" + bytes(20), "elf"),
        (b"\xcf\xfa\xed\xfe" + bytes(20), "macho"),
        (b"\xca\xfe\xba\xbe\x00\x00\x00\x02" + bytes(20), "macho"),  # universal, 2 archs
        (b"\xca\xfe\xba\xbe\x00\x00\x00\x41" + bytes(20), "java_class"),  # Java 21
        (b"\x00asm\x01\x00\x00\x00", "wasm"),
        (b"dex\n035\x00" + bytes(20), "dex"),
        (b"#!/bin/sh\necho hi\n", "script"),
        (LNK, "lnk"),
        (b"REGEDIT4\r\n", "reg"),
        ("\ufeffWindows Registry Editor Version 5.00".encode("utf-16-le"), "reg"),
        (zip_of("a.txt", "b.txt"), "zip"),
        (b"PK\x05\x06" + bytes(18), "zip"),  # empty zip
        (zip_of("META-INF/MANIFEST.MF", "a/B.class"), "jar"),
        (zip_of("AndroidManifest.xml", "classes.dex"), "apk"),
        (zip_of("[Content_Types].xml", "word/document.xml"), "zip_document"),
        (zip_of("mimetype", "content.xml", first_stored=b"application/epub+zip"), "zip_document"),
        (zip_of("mimetype", "META-INF/manifest.xml", first_stored=b"x"), "zip_document"),
        (b"Rar!\x1a\x07\x00" + bytes(20), "rar"),
        (b"Rar!\x1a\x07\x01\x00" + bytes(20), "rar"),
        (b"7z\xbc\xaf\x27\x1c\x00\x04" + bytes(20), "7z"),
        (gzip.compress(b"hello"), "gzip"),
        (bz2.compress(b"hello"), "bzip2"),
        (bz2.compress(b""), "bzip2"),
        (lzma.compress(b"hello"), "xz"),
        (b"\x28\xb5\x2f\xfd" + bytes(10), "zstd"),
        (b"LZIP\x01" + bytes(10), "lzip"),
        (b"MSCF\x00\x00\x00\x00" + bytes(30), "cab"),
        (tar_of(), "tar"),
        (ISO, "iso"),
        (b"!<arch>\ndebian-binary   ", "ar"),
        (b"xar!\x00\x1c" + bytes(20), "xar"),
        (b"conectix" + bytes(20), "vhd"),
        (b"vhdxfile" + bytes(20), "vhdx"),
        (b"\x60\xea" + bytes(20), "arj"),
        (b"\x00" * 7 + b"**ACE**" + bytes(10), "ace"),
        (b"xx-lh5-" + bytes(10), "lzh"),
        (ole(MSI_CLSID), "msi"),
        (ole(WORD_CLSID), "ole"),
        (b"Cr24\x03\x00\x00\x00", "crx"),
        (b"\xed\xab\xee\xdb\x03\x00", "rpm"),
    ],
)
def test_sniff(head, kind):
    assert sniff(head[:HEAD_BYTES]) == kind


@pytest.mark.parametrize(
    "head",
    [
        b"\x89PNG\r\n\x1a\n" + bytes(30),
        b"\xff\xd8\xff\xe0" + bytes(30),
        b"GIF89a" + bytes(30),
        b"%PDF-1.7\n",
        b"RIFF\x00\x00\x00\x00WEBPVP8 ",
        b"\x00\x00\x00\x18ftypmp42",
        b"hello world",
        b"MZ",  # too short for a DOS header: just text
        b"BZh9 not bzip",
        b"",
    ],
)
def test_sniff_harmless_or_unknown(head):
    assert sniff(head) == ""


def test_iso_needs_the_whole_head():
    assert sniff(ISO[:0x8000]) == ""


def test_kind_sets_are_disjoint():
    assert not EXECUTABLE_KINDS & ARCHIVE_KINDS


@pytest.mark.parametrize(
    ("kind", "name", "expected"),
    [
        ("pe", "cat.png", "program"),
        ("pe", "cat", "program"),
        ("elf", "notes.txt", "program"),
        ("zip", "song.mp3", "archive"),
        ("msi", "report.doc", "program"),
        ("zip_document", "report.docx", None),
        ("zip_document", "Budget.XLSX", None),
        ("zip_document", "cat.png", "archive"),
        ("ole", "old.doc", None),
        ("ole", "cat.jpg", "archive"),
        ("pe", "setup.exe", None),  # the name says it: executable_attachment's job
        ("zip", "stuff.zip", None),
        ("", "cat.png", None),
        ("mystery", "cat.png", None),
    ],
)
def test_dangerous_kind(kind, name, expected):
    assert dangerous_kind(kind, name) == expected


def test_names():
    assert extensions("Photo.PNG.exe. ") == [".png", ".exe"]
    assert is_dangerous_name("a.tar.gz") and is_dangerous_name("x.APK")
    assert not is_dangerous_name("clip.mp4") and not is_dangerous_name("README")


# --- cross-check with file(1), when installed (the bot never needs it) ---


def _file_says(path: Path) -> str:
    return subprocess.run(["file", "-b", str(path)], capture_output=True, text=True).stdout


@pytest.mark.skipif(shutil.which("file") is None, reason="file(1) not installed")
@pytest.mark.parametrize(
    ("data", "kind", "word"),
    [
        (zip_of("a.txt"), "zip", "zip"),
        (zip_of("META-INF/MANIFEST.MF", "A.class"), "jar", "zip"),
        (tar_of(), "tar", "tar"),
        (gzip.compress(b"hello"), "gzip", "gzip"),
        (bz2.compress(b"hello"), "bzip2", "bzip2"),
        (lzma.compress(b"hello"), "xz", "xz"),
        (b"#!/bin/sh\necho hi\n", "script", "script"),
        (pe(), "pe", "pe"),
    ],
)
def test_agrees_with_file_command(tmp_path, data, kind, word):
    path = tmp_path / "sample.png"
    path.write_bytes(data)
    assert sniff(data) == kind
    assert word in _file_says(path).casefold()


@pytest.mark.skipif(shutil.which("file") is None, reason="file(1) not installed")
def test_python_interpreter_is_a_program(tmp_path):
    exe = Path(sys.executable).resolve()
    head = exe.read_bytes()[:HEAD_BYTES]
    said = _file_says(exe).casefold()
    expected = {"elf": "elf", "mach-o": "macho", "pe32": "pe"}
    kind = next((k for word, k in expected.items() if word in said), None)
    if kind is None:
        pytest.skip(f"unexpected interpreter format: {said}")
    assert sniff(head) == kind
