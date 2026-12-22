from vezina.games.events import DEFAULT_GIFS
from vezina.services import gifs


def test_media_url_passthrough():
    assert gifs.media("https://x/a.gif") == ("https://x/a.gif", None)
    assert gifs.media(None) == (None, None)


def test_media_local_file_is_attached():
    url, file = gifs.media(DEFAULT_GIFS["goal"])
    assert url == "attachment://goal.gif"
    assert file is not None
    assert file.filename == "goal.gif"


def test_label():
    assert gifs.label("https://x/a.gif") == "https://x/a.gif"
    assert gifs.label("/some/dir/goal.gif") == "goal.gif (built-in)"


def test_media_missing_local_file_falls_back_to_default(tmp_path):
    url, file = gifs.media(str(tmp_path / "team_gifs" / "TOR-goal-1.gif"))
    assert url == "attachment://goal.gif"
    assert file is not None
    assert file.filename == "goal.gif"


def test_missing_team_file_falls_back_to_its_events_default(tmp_path):
    """A deleted approved win GIF shows the built-in win GIF, not the goal one."""
    assert gifs.default_for("win") == DEFAULT_GIFS["win"]
    assert gifs.default_for("powerplay") == DEFAULT_GIFS["powerplay"]
    assert gifs.default_for("period_end") == DEFAULT_GIFS["goal"]
    missing = str(tmp_path / "team_gifs" / "TOR-win.gif")
    url, file = gifs.media(missing, gifs.default_for("win"))
    assert url == "attachment://win.gif"
    assert file is not None and file.filename == "win.gif"


def test_media_missing_fallback_means_no_image(tmp_path):
    missing = str(tmp_path / "gone.gif")
    assert gifs.media(missing, fallback=str(tmp_path / "also-gone.gif")) == (None, None)
    assert gifs.media(missing, fallback=None) == (None, None)
    url, file = gifs.media(missing, fallback="https://x/a.gif")
    assert (url, file) == ("https://x/a.gif", None)
