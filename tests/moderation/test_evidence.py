import io
import os
import shutil
import subprocess
import zipfile
from types import SimpleNamespace

import pytest

from vezina.moderation.evidence import (
    LIMIT_MARGIN,
    ZIP_MAX_BYTES,
    Download,
    build_evidence,
    evidence_dir,
    evidence_messages,
    evidence_text,
    safe_name,
    save,
    sha256,
    zip_limit,
)

MALWARE = b"MZ" + os.urandom(3000)
TEXT = b"hello hello hello " * 200


def open_zip(data: bytes, password: bytes = b"infected") -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    zf.setpassword(password)
    return zf


def evidence_zip(*files: tuple[str, bytes]) -> bytes:
    """The evidence ZIP of (name, bytes) pairs; entries are named 01_<name>, 02_..."""
    downloads = [Download(name, len(data), sha256(data), data) for name, data in files]
    zip_bytes = build_evidence(downloads, ZIP_MAX_BYTES).zip_bytes
    assert zip_bytes is not None
    return zip_bytes


def test_stdlib_zipfile_reads_the_encrypted_zip():
    data = evidence_zip(("a.exe", MALWARE), ("b.txt", TEXT), ("empty", b""))
    zf = open_zip(data)
    assert zf.testzip() is None
    assert zf.read("01_a.exe") == MALWARE and zf.read("02_b.txt") == TEXT
    assert zf.read("03_empty") == b""
    infos = {i.filename: i for i in zf.infolist()}
    assert all(i.flag_bits & 1 for i in infos.values())  # every entry encrypted
    assert infos["02_b.txt"].compress_type == zipfile.ZIP_DEFLATED
    assert infos["01_a.exe"].compress_type == zipfile.ZIP_STORED  # random: deflate doesn't help


def test_wrong_password_and_no_password_fail():
    data = evidence_zip(("a.exe", MALWARE))
    with pytest.raises(RuntimeError):
        zipfile.ZipFile(io.BytesIO(data)).read("01_a.exe")
    with pytest.raises((RuntimeError, zipfile.BadZipFile)):
        open_zip(data, b"wrong").read("01_a.exe")


def test_plaintext_does_not_appear_in_the_zip():
    data = evidence_zip(("b.txt", TEXT))
    assert b"hello hello" not in data
    # a whole PE header wouldn't survive encryption (2 bytes like "MZ" do by chance)
    assert MALWARE[:16] not in evidence_zip(("a", MALWARE))[30:]


@pytest.mark.skipif(shutil.which("unzip") is None, reason="unzip not installed")
def test_unzip_tool_accepts_it(tmp_path):
    path = tmp_path / "e.zip"
    path.write_bytes(evidence_zip(("a.exe", MALWARE), ("b.txt", TEXT)))
    result = subprocess.run(["unzip", "-P", "infected", "-t", str(path)], capture_output=True)
    assert result.returncode == 0, result.stdout


def test_build_evidence_caps_at_the_limit_and_lists_the_rest():
    big = os.urandom(20_000)
    files = [
        Download("big.exe", len(big), sha256(big), big),
        Download("small.exe", len(MALWARE), sha256(MALWARE), MALWARE),
        Download("gone.zip", 900),  # download failed
        Download("huge.iso", 10**9, too_big=True),  # over the size kept: not hashed
    ]
    evidence = build_evidence(
        files, limit=10_000 + LIMIT_MARGIN, links=["https://evil.example/x.zip"]
    )
    assert [r.name for r in evidence.stored] == ["small.exe"]
    assert evidence.stored[0].sha256 == sha256(MALWARE)
    notes = {r.name: (r.note, r.sha256) for r in evidence.left_out}
    assert notes == {
        "big.exe": ("too big", sha256(big)),
        "gone.zip": ("not downloaded", ""),
        "huge.iso": ("too big", ""),
    }
    assert evidence.zip_bytes is not None and len(evidence.zip_bytes) <= 10_000
    assert open_zip(evidence.zip_bytes).read("02_small.exe") == MALWARE
    assert evidence.links == ("https://evil[.]example/x[.]zip",)


def test_build_evidence_without_files_has_no_zip():
    evidence = build_evidence([], limit=10**6, links=[])
    assert evidence.zip_bytes is None and not evidence.stored and not evidence.left_out


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("cat.png", "01_cat.png"),
        ("../../etc/passwd", "01_passwd"),
        ("C:\\x\\evil.exe", "01_evil.exe"),
        ("..", "01_file"),
        ("a\x00b<>.exe", "01_a_b_.exe"),
    ],
)
def test_safe_name(name, expected):
    assert safe_name(1, name) == expected


def test_evidence_text_never_has_a_live_link():
    evidence = build_evidence(
        [Download("a.exe", len(MALWARE), sha256(MALWARE), MALWARE), Download("b.zip", 5)],
        limit=10**6,
        links=["https://evil.example/x.exe", "evil.example/```a"],
    )
    text = evidence_text(7, evidence)
    assert text.startswith("**Evidence for report #7**")
    assert "`infected`" in text and sha256(MALWARE) in text and "not in the ZIP" in text
    assert "evil.example" not in text and "evil[.]example" in text
    body = text.split("```\n", 1)[1]
    assert body.count("```") == 1  # a link can't close the code block early


def test_evidence_dir_and_save(tmp_path):
    config = SimpleNamespace(bot=SimpleNamespace(db_path=str(tmp_path / "vezina.sqlite3")))
    directory = evidence_dir(config)
    assert directory is not None and directory == tmp_path / "evidence"
    path = save(directory, "x.zip", b"zip")
    assert path.read_bytes() == b"zip"
    assert path.stat().st_mode & 0o777 == 0o600 and directory.stat().st_mode & 0o777 == 0o700
    assert evidence_dir(SimpleNamespace(bot=SimpleNamespace(db_path=":memory:"))) is None


def test_a_file_that_wont_fit_is_never_encrypted(monkeypatch):
    """Encryption is ~1 s/MiB of pure Python: size is checked on the compressed
    bytes first, so oversized incompressible uploads cost no cipher time."""
    from vezina.moderation import evidence

    calls = []
    real = evidence.ZipCrypto.encrypt

    def spy(self, data):
        calls.append(len(data))
        return real(self, data)

    monkeypatch.setattr(evidence.ZipCrypto, "encrypt", spy)
    big = os.urandom(150_000)  # incompressible, under 2x the budget
    limit = 100_000 + LIMIT_MARGIN
    result = build_evidence([Download("x.zip", len(big), sha256(big), big)], limit)
    assert result.zip_bytes is None
    assert [r.note for r in result.left_out] == ["too big"]
    assert calls == []


def test_zip_limit_caps_a_boosted_servers_upload_limit():
    """The cipher is pure Python (~1 s/MiB holding the GIL): a 100 MiB upload
    limit mustn't mean minutes of encryption."""
    assert zip_limit(8 * 1024 * 1024) == 8 * 1024 * 1024
    assert zip_limit(100 * 1024 * 1024) == ZIP_MAX_BYTES == 10 * 1024 * 1024


def test_evidence_messages_split_the_listing_in_code_blocks():
    links = [f"https://evil.example/{'a' * 60}{i}" for i in range(80)]
    evidence = build_evidence(
        [Download("a.exe", len(MALWARE), sha256(MALWARE), MALWARE)], limit=10**6, links=links
    )
    messages = evidence_messages(7, evidence, 2000, " (files not attached)")
    assert len(messages) > 1 and all(len(m) <= 2000 for m in messages)
    assert messages[0].startswith("**Evidence for report #7** (files not attached)\n")
    assert all(m.count("```") == 2 and m.endswith("```") for m in messages)
    listed = "".join(messages)
    assert sha256(MALWARE) in listed and "evil.example" not in listed
    assert all(f"evil[.]example/{'a' * 60}{i}" in listed for i in range(80))
    # one message when it fits: evidence_text with the note
    small = build_evidence([], limit=10**6, links=["https://evil.example/x"])
    assert evidence_messages(None, small, 2000) == [evidence_text(None, small)]
    assert evidence_messages(None, build_evidence([], limit=10**6), 2000) == ["**Evidence**"]


def test_evidence_messages_cut_a_line_too_long_for_one():
    evidence = build_evidence([], limit=10**6, links=["https://evil.example/" + "b" * 3000])
    messages = evidence_messages(1, evidence, 500)
    assert all(len(m) <= 500 for m in messages)
    assert messages[0] == "**Evidence for report #1**\n```\nlinks (defanged):\n```"
