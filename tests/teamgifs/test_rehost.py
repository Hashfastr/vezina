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
