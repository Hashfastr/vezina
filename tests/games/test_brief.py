import io
from pathlib import Path

from PIL import Image

from vezina.games import brief
from vezina.games.brief import BOLD, FONT, Brief, TeamBrief


def team(abbrev, **kw):
    return TeamBrief(abbrev, kw.pop("name", abbrev), (200, 0, 0), "1-0-0 · 2 pts", "", **kw)


def test_fit_size_never_exceeds_the_width():
    long = "Columbus Blue Jackets " * 3
    size = brief.fit_size([long], BOLD, 46, 600)
    assert (size < 46 and brief.text_width(long, BOLD, size) <= 600) or size == brief.MIN_SIZE


def test_largest_size_shrinks_to_the_first_fit_or_the_minimum():
    tried = []

    def fits(size):
        tried.append(size)
        return size <= 20

    assert brief.largest_size(23, fits) == 20 and tried == [23, 22, 21, 20]
    assert brief.largest_size(30, lambda s: False) == brief.MIN_SIZE
    assert brief.largest_size(30, lambda s: True) == 30


def test_clip_cuts_with_an_ellipsis():
    text = "X" * 200
    clipped = brief.clip(text, FONT, brief.MIN_SIZE, 300)
    assert clipped.endswith("…") and brief.text_width(clipped, FONT, brief.MIN_SIZE) <= 300
    assert brief.clip("short", FONT, 20, 300) == "short"


def test_render_handles_missing_data_and_long_text():
    data = Brief(
        away=team("AAA", name="A" * 120, logo=Path("/nonexistent.png")),
        home=team("BBB", goalies=[("G" * 80, "99-99-99", "9.99", ".999")]),
        leaders=[("Points", "Z" * 90, "Y" * 90)],
        watch=["US  " + "N" * 300],
        out_of_market=["O" * 300],
    )
    with Image.open(io.BytesIO(brief.render(data))) as img:
        assert img.width == brief.WIDTH
        full = img.height
    bare = brief.render(Brief(away=team("AAA"), home=team("BBB")))  # no leaders, no watch
    with Image.open(io.BytesIO(bare)) as img:
        assert img.height < full  # as tall as its content


def test_background_runs_home_to_away_under_a_light_wash():
    image = brief.background((0, 0, 200), (200, 0, 0), 100).convert("RGB")
    top, bottom = image.getpixel((10, 0)), image.getpixel((10, 99))
    assert isinstance(top, tuple) and isinstance(bottom, tuple)
    assert top[2] > top[0] and bottom[0] > bottom[2]  # blue (home) at the top, red at the bottom
    assert min(top) > 0  # the gray wash lifts every channel


def test_shade_keeps_light_team_colours_dark_enough_for_white_text():
    for color in ((255, 184, 28), (153, 217, 217), (0, 0, 0), (4, 30, 66)):
        r, g, b = brief.shade(color)
        assert 0.2126 * r + 0.7152 * g + 0.0722 * b <= brief.MAX_LUMA + 1


def test_content_is_centred_horizontally():
    data = Brief(
        away=team("AAA"),
        home=team("BBB"),
        leaders=[("Points", "A. Short (1)", "B. Short (1)")],
        watch=["US  NET"],
    )
    with Image.open(io.BytesIO(brief.render(data))) as img:
        # text is pure white; the background (gradient + wash) never is
        white = img.convert("L").point(lambda v: 255 if v >= 250 else 0)  # pyright: ignore[reportOperatorIssue]
        box = white.getbbox()
    assert box is not None
    left, right = box[0], brief.WIDTH - box[2]
    assert abs(left - right) <= 2


def test_render_puts_the_invite_at_the_bottom():
    from vezina.games.card import Invite

    data = Brief(away=team("AAA"), home=team("BBB"))
    with Image.open(io.BytesIO(brief.render(data))) as img:
        plain = img.height
    with Image.open(io.BytesIO(brief.render(data, Invite("Hockey Freaks", "https://x/1")))) as img:
        assert img.height > plain
