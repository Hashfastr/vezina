from vezina.games.events import DEFAULT_GIFS
from vezina.services import gifs


def test_media_url_passthrough():
    assert gifs.media("https://x/a.gif") == ("https://x/a.gif", None)
    assert gifs.media(None) == (None, None)


def test_media_local_file_is_attached():
    url, file = gifs.media(DEFAULT_GIFS["goal"])
    assert url == "attachment://goal.gif"
    assert file.filename == "goal.gif"


def test_label():
    assert gifs.label("https://x/a.gif") == "https://x/a.gif"
    assert gifs.label("/some/dir/goal.gif") == "goal.gif (built-in)"
