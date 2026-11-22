import httpx
import pytest
import respx

from vezina.teamgifs import rehost

URL = "https://media.example/goal.gif"


@pytest.mark.parametrize(
    ("data", "ext"),
    [
        (b"GIF89a....", ".gif"),
        (b"\x89PNG\r\n\x1a\n...", ".png"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", ".webp"),
        (b"\x00\x00\x00\x18ftypmp42", ".mp4"),
        (b"\x00\x00\x00\x18ftypisom", ".mp4"),
        (b"\x00\x00\x00\x18ftypdash", ".mp4"),
        (b"\x00\x00\x00\x18ftypheic", None),  # HEIC photo
        (b"\x00\x00\x00\x14ftypqt  ", None),  # QuickTime
        (b"\x00\x00\x00\x18ftypavif", None),
        (b"<!doctype html>", None),
    ],
)
def test_media_extension(data, ext):
    assert rehost.media_extension(data) == ext


@respx.mock
async def test_download_saves_a_copy(tmp_path):
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"GIF89a-frames"))
    async with httpx.AsyncClient() as http:
        path = await rehost.download(http, URL, "TOR-goal-1", tmp_path)
    assert path == tmp_path / "TOR-goal-1.gif"
    assert path.read_bytes() == b"GIF89a-frames"


@respx.mock
async def test_download_rejects_pages(tmp_path):
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"<html>tenor page</html>"))
    async with httpx.AsyncClient() as http:
        with pytest.raises(rehost.NotMedia):
            await rehost.download(http, URL, "x", tmp_path)
    assert list(tmp_path.iterdir()) == []


@respx.mock
async def test_download_rejects_heic(tmp_path):
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"\x00\x00\x00\x18ftypheic"))
    async with httpx.AsyncClient() as http:
        with pytest.raises(rehost.NotMedia):
            await rehost.download(http, URL, "x", tmp_path)


@respx.mock
async def test_fetch_returns_bytes_and_extension():
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"GIF89a-x"))
    async with httpx.AsyncClient() as http:
        assert await rehost.fetch(http, URL) == (b"GIF89a-x", ".gif")


@pytest.fixture
def gif_dir(monkeypatch, tmp_path):
    d = tmp_path / "team_gifs"
    monkeypatch.setattr(rehost, "GIF_DIR", d)
    return d


def test_pending_lifecycle(gif_dir):
    assert rehost.pending_file(3) is None
    path = rehost.save_pending(3, b"GIF89a", ".gif")
    assert path == gif_dir / "pending" / "3.gif" and path.read_bytes() == b"GIF89a"
    assert [p.name for p in path.parent.iterdir()] == ["3.gif"]  # no temp file left
    (path.parent / "3.gif.part-abcd").write_bytes(b"half")
    (path.parent / "33.gif").write_bytes(b"other")
    assert rehost.pending_file(3) == path
    stored = rehost.promote(path, "TOR-goal-3")
    assert stored == gif_dir / "TOR-goal-3.gif" and stored.read_bytes() == b"GIF89a"
    assert rehost.pending_file(3) is None
    rehost.discard_pending(33)
    assert rehost.pending_file(33) is None


def test_remove_stored_only_touches_files_in_the_gif_dir(gif_dir, tmp_path):
    gif_dir.mkdir()
    stored, outside = gif_dir / "TOR-goal-1.gif", tmp_path / "goal.gif"
    pending = gif_dir / "pending" / "4.gif"
    pending.parent.mkdir()
    for p in (stored, outside, pending):
        p.write_bytes(b"GIF89a")
    assert rehost.remove_stored(str(outside)) is False
    assert rehost.remove_stored(str(pending)) is False
    assert rehost.remove_stored(str(gif_dir / ".." / "goal.gif")) is False
    assert rehost.remove_stored("https://example.com/a.gif") is False
    assert rehost.remove_stored(str(stored)) is True
    assert not stored.exists() and outside.exists() and pending.exists()
