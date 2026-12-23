import io
import os
import shutil
import subprocess
import zipfile
from types import SimpleNamespace

import pytest

from vezina.moderation.evidence import (
    LIMIT_MARGIN,
    Download,
    build_evidence,
    defang,
    encrypted_zip,
    evidence_dir,
    evidence_text,
    safe_name,
    save,
    sha256,
)

MALWARE = b"MZ" + os.urandom(3000)
TEXT = b"hello hello hello " * 200


def open_zip(data: bytes, password: bytes = b"infected") -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    zf.setpassword(password)
    return zf


def test_stdlib_zipfile_reads_the_encrypted_zip():
    data = encrypted_zip([("a.exe", MALWARE), ("b.txt", TEXT), ("empty", b"")])
    zf = open_zip(data)
    assert zf.testzip() is None
    assert zf.read("a.exe") == MALWARE and zf.read("b.txt") == TEXT and zf.read("empty") == b""
    infos = {i.filename: i for i in zf.infolist()}
    assert all(i.flag_bits & 1 for i in infos.values())  # every entry encrypted
    assert infos["b.txt"].compress_type == zipfile.ZIP_DEFLATED
    assert infos["a.exe"].compress_type == zipfile.ZIP_STORED  # random: deflate doesn't help


def test_wrong_password_and_no_password_fail():
    data = encrypted_zip([("a.exe", MALWARE)])
    with pytest.raises(RuntimeError):
        zipfile.ZipFile(io.BytesIO(data)).read("a.exe")
    with pytest.raises((RuntimeError, zipfile.BadZipFile)):
        open_zip(data, b"wrong").read("a.exe")


def test_plaintext_does_not_appear_in_the_zip():
    data = encrypted_zip([("b.txt", TEXT)])
    assert b"hello hello" not in data
    # a whole PE header wouldn't survive encryption (2 bytes like "MZ" do by chance)
    assert MALWARE[:16] not in encrypted_zip([("a", MALWARE)])[30:]


@pytest.mark.skipif(shutil.which("unzip") is None, reason="unzip not installed")
def test_unzip_tool_accepts_it(tmp_path):
    path = tmp_path / "e.zip"
    path.write_bytes(encrypted_zip([("a.exe", MALWARE), ("b.txt", TEXT)]))
    result = subprocess.run(["unzip", "-P", "infected", "-t", str(path)], capture_output=True)
    assert result.returncode == 0, result.stdout


def test_build_evidence_caps_at_the_limit_and_lists_the_rest():
    big = os.urandom(20_000)
    files = [
        Download("big.exe", len(big), sha256(big), big),
        Download("small.exe", len(MALWARE), sha256(MALWARE), MALWARE),
        Download("gone.zip", 900),  # download failed
        Download("huge.iso", 10**9, "ab" * 32),  # hashed, too big to keep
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
        "huge.iso": ("too big", "ab" * 32),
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


def test_defang_replaces_every_dot():
    assert defang("https://a.b.c/d.exe?x=1.2") == "https://a[.]b[.]c/d[.]exe?x=1[.]2"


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
