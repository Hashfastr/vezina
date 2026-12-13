"""What a file really is, from its name and from its first bytes. Pure.

`sniff(head)` reads the magic bytes at the start of a file (the cog fetches
the first `HEAD_BYTES` of each attachment) and names its kind, or "" when it
is not recognised. `dangerous_kind(kind, filename)` says whether that kind is
a program or an archive that the file's name hides.

Decisions:
- Every archive or disk image counts, compressed or not (zip, rar, 7z, tar,
  gzip, ISO, VHD, ...): the owner wants "any archive file" out.
- ZIP-based documents (Word/Excel/PowerPoint OOXML, OpenDocument, EPUB) and
  OLE compound files (old .doc/.xls/.ppt/.msg) are containers too. They pass
  only under a document name ("report.docx" is fine); under any other name
  ("cat.png") they are a disguised archive. An OLE file whose root storage is
  a Windows Installer (MSI/MSP/MST) is a program whatever its name.
- A ZIP holding Java or Android code (META-INF/MANIFEST.MF, *.class,
  classes.dex, AndroidManifest.xml) is a jar/apk: a program.
- `CA FE BA BE` starts both a Mach-O universal binary and a Java class file;
  the next 4 bytes tell them apart (`file` does the same). Both are programs.
- Text-only formats (.js, .vbs, .ps1, .hta, .bat) have no magic bytes and are
  judged by name only; "#!" scripts and .reg files are recognised.
- Not head-detectable, so judged by name only: DMG (its "koly" block is a
  trailer), raw .img, legacy .lzma.
"""

from __future__ import annotations

import struct

HEAD_BYTES = 64 * 1024

# fmt: off
EXECUTABLE_EXTENSIONS = frozenset({
    # Windows programs, installers, libraries, shortcuts, scripts
    ".exe", ".scr", ".bat", ".cmd", ".com", ".msi", ".msp", ".mst", ".msix",
    ".msixbundle", ".appx", ".appxbundle", ".application", ".appref-ms", ".gadget",
    ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".wsc",
    ".ws", ".hta", ".dll", ".sys", ".drv", ".ocx", ".cpl", ".msc", ".lnk", ".url",
    ".pif", ".scf", ".inf", ".reg", ".chm", ".xll", ".settingcontent-ms",
    ".library-ms", ".jnlp",
    # Java, Android, browser extensions, WebAssembly
    ".jar", ".apk", ".apks", ".xapk", ".aab", ".dex", ".class", ".xpi", ".crx", ".wasm",
    # Unix/macOS programs, scripts and packages
    ".sh", ".bash", ".zsh", ".csh", ".ksh", ".command", ".run", ".bin", ".elf",
    ".out", ".so", ".dylib", ".app", ".dmg", ".pkg", ".mpkg", ".deb", ".rpm",
    ".appimage", ".snap", ".flatpak",
    # disk images (mount to run what's inside)
    ".iso", ".img", ".vhd", ".vhdx", ".vmdk", ".qcow2",
})
ARCHIVE_EXTENSIONS = frozenset({
    ".zip", ".zipx", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".tbz", ".tbz2",
    ".xz", ".txz", ".zst", ".tzst", ".lz", ".tlz", ".lzma", ".lz4", ".z", ".taz",
    ".cab", ".arj", ".ace", ".lzh", ".lha", ".uue", ".xxe", ".cpio", ".ar",
    ".wim", ".xar", ".sit", ".sitx", ".zoo", ".arc", ".pea", ".001",
})
# containers that are fine under these names (see the module docstring)
ZIP_DOCUMENT_EXTENSIONS = frozenset({
    ".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm", ".pptx",
    ".pptm", ".potx", ".ppsx", ".odt", ".ods", ".odp", ".odg", ".odf", ".ott", ".epub",
    ".vsdx", ".3mf", ".kmz", ".pages", ".numbers", ".key",
})
OLE_DOCUMENT_EXTENSIONS = frozenset({
    ".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot", ".msg", ".pub", ".vsd",
    ".mpp", ".wps",
})
EXECUTABLE_KINDS = frozenset({
    "pe", "dos_exe", "elf", "macho", "java_class", "wasm", "dex", "script", "lnk",
    "msi", "jar", "apk", "crx", "rpm", "chm", "reg",
})
ARCHIVE_KINDS = frozenset({
    "zip", "rar", "7z", "gzip", "bzip2", "xz", "zstd", "lzip", "lz4", "compress",
    "cab", "tar", "iso", "arj", "ace", "lzh", "ar", "xar", "wim", "vhd", "vhdx",
    "qcow", "vmdk",
})
# fmt: on
DOCUMENT_CONTAINERS = {"zip_document": ZIP_DOCUMENT_EXTENSIONS, "ole": OLE_DOCUMENT_EXTENSIONS}

# Windows Installer root storage CLSIDs (installer, patch, transform), as stored on disk
_MSI_CLSIDS = frozenset(
    bytes.fromhex(h)
    for h in (
        "8410 0c00 0000 0000 c000 0000 0000 0046",
        "8610 0c00 0000 0000 c000 0000 0000 0046",
        "8210 0c00 0000 0000 c000 0000 0000 0046",
    )
)
_LNK_HEADER = bytes.fromhex("4c000000 01140200 00000000 c0000000 00000046")
_OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_ISO_OFFSETS = (0x8001, 0x8801, 0x9001)

# (offset, magic, kind): checked in order, first match wins
_MAGIC: tuple[tuple[int, bytes, str], ...] = (
    (0, b"\x7fELF", "elf"),
    (0, b"\xfe\xed\xfa\xce", "macho"),
    (0, b"\xfe\xed\xfa\xcf", "macho"),
    (0, b"\xce\xfa\xed\xfe", "macho"),
    (0, b"\xcf\xfa\xed\xfe", "macho"),
    (0, b"\xca\xfe\xba\xbf", "macho"),  # 64-bit universal binary
    (0, b"\x00asm", "wasm"),
    (0, b"dex\n", "dex"),
    (0, b"Cr24", "crx"),
    (0, b"\xed\xab\xee\xdb", "rpm"),
    (0, b"ITSF\x03\x00\x00\x00", "chm"),
    (0, b"REGEDIT4", "reg"),
    (0, "\ufeffWindows Registry Editor".encode("utf-16-le"), "reg"),
    (0, b"Windows Registry Editor", "reg"),
    (0, b"Rar!\x1a\x07", "rar"),
    (0, b"7z\xbc\xaf\x27\x1c", "7z"),
    (0, b"\x1f\x8b", "gzip"),
    (0, b"\xfd7zXZ\x00", "xz"),
    (0, b"\x28\xb5\x2f\xfd", "zstd"),
    (0, b"LZIP", "lzip"),
    (0, b"\x04\x22\x4d\x18", "lz4"),
    (0, b"\x1f\x9d", "compress"),
    (0, b"MSCF\x00\x00\x00\x00", "cab"),
    (0, b"\x60\xea", "arj"),
    (7, b"**ACE**", "ace"),
    (0, b"!<arch>\n", "ar"),  # .deb packages, static libraries
    (0, b"xar!", "xar"),  # macOS .pkg
    (0, b"MSWIM\x00\x00\x00", "wim"),
    (0, b"conectix", "vhd"),
    (0, b"vhdxfile", "vhdx"),
    (0, b"QFI\xfb", "qcow"),
    (0, b"KDMV", "vmdk"),
    (257, b"ustar", "tar"),
)


def extensions(filename: str) -> list[str]:
    """All dotted suffixes, lowercased, ignoring trailing dots/spaces Windows drops."""
    name = filename.casefold().strip().rstrip(". ")
    return ["." + part for part in name.split(".")[1:]]


def last_extension(filename: str) -> str:
    found = extensions(filename)
    return found[-1] if found else ""


def _pe(head: bytes) -> str:
    """A DOS/Windows program: "MZ" and a full DOS header; "pe" when the PE
    header it points to is there."""
    if len(head) < 64:
        return ""
    (offset,) = struct.unpack_from("<I", head, 0x3C)
    if head[offset : offset + 4] == b"PE\x00\x00":
        return "pe"
    return "dos_exe"


def _cafebabe(head: bytes) -> str:
    """Mach-O universal binary (a small architecture count) or a Java class
    (minor/major version, major >= 45)."""
    if len(head) < 8:
        return ""
    (count,) = struct.unpack_from(">I", head, 4)
    return "macho" if 0 < count < 45 else "java_class"


def _zip_names(head: bytes) -> list[bytes]:
    """Entry names from the local file headers at the start of a ZIP."""
    names, pos = [], 0
    while head[pos : pos + 4] == b"PK\x03\x04" and pos + 30 <= len(head):
        flags, size, name_len, extra_len = struct.unpack_from("<6xH10xI4xHH", head, pos)
        names.append(head[pos + 30 : pos + 30 + name_len])
        if flags & 0x08:  # sizes follow the data: can't skip to the next entry
            break
        pos += 30 + name_len + extra_len + size
    return names


def _zip(head: bytes) -> str:
    names = _zip_names(head)
    if names[:1] == [b"mimetype"]:  # OpenDocument / EPUB: "mimetype" comes first
        return "zip_document"
    if any(n == b"[Content_Types].xml" for n in names) or b"[Content_Types].xml" in head:
        return "zip_document"  # Office Open XML
    if any(n in (b"AndroidManifest.xml", b"classes.dex") for n in names):
        return "apk"
    if any(n == b"META-INF/MANIFEST.MF" or n.endswith(b".class") for n in names):
        return "jar"
    return "zip"


def _ole(head: bytes) -> str:
    """OLE compound file: an MSI when the root storage carries an installer CLSID."""
    try:
        (shift,) = struct.unpack_from("<H", head, 0x1E)
        (first_dir,) = struct.unpack_from("<I", head, 0x30)
        root = (first_dir + 1) << shift  # the root entry is the first directory entry
        clsid = head[root + 0x50 : root + 0x60]
    except struct.error:
        return "ole"
    return "msi" if clsid in _MSI_CLSIDS else "ole"


def _bzip2(head: bytes) -> bool:
    """ "BZh" + block size digit + a block (pi) or end-of-stream (sqrt pi) magic."""
    return (
        head[:3] == b"BZh"
        and len(head) >= 10
        and head[3] in b"123456789"
        and head[4:10] in (b"1AY&SY", b"\x17rE8P\x90")
    )


def sniff(head: bytes) -> str:
    """The kind of file `head` (its first bytes) starts, or "" if unrecognised."""
    if head[:2] == b"MZ":
        return _pe(head)
    if head[:4] == b"\xca\xfe\xba\xbe":
        return _cafebabe(head)
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return _zip(head)
    if head[:8] == _OLE_MAGIC:
        return _ole(head)
    if head[:20] == _LNK_HEADER:
        return "lnk"
    if head[:2] == b"#!":
        return "script"
    if _bzip2(head):
        return "bzip2"
    if head[2:5] == b"-lh" and head[6:7] == b"-":
        return "lzh"
    for offset, magic, kind in _MAGIC:
        if head[offset : offset + len(magic)] == magic:
            return kind
    if any(head[o : o + 5] == b"CD001" for o in _ISO_OFFSETS):
        return "iso"
    return ""


def is_dangerous_name(filename: str) -> bool:
    """The name itself says program or archive."""
    ext = last_extension(filename)
    return ext in EXECUTABLE_EXTENSIONS or ext in ARCHIVE_EXTENSIONS


def dangerous_kind(kind: str, filename: str) -> str | None:
    """ "program" or "archive" when a file of `kind` named `filename` is one its
    name doesn't own up to, else None (unknown, harmless, or named for what it
    is: a name that already says program/archive is the name detectors' job)."""
    if not kind or is_dangerous_name(filename):
        return None
    if kind in EXECUTABLE_KINDS:
        return "program"
    if kind in ARCHIVE_KINDS:
        return "archive"
    if kind in DOCUMENT_CONTAINERS and last_extension(filename) not in DOCUMENT_CONTAINERS[kind]:
        return "archive"
    return None
