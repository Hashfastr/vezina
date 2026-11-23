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
    )
    png = brief.render(data)
    with Image.open(io.BytesIO(png)) as img:
        assert img.size == Image.open(brief.BACKGROUND).size
    assert brief.render(Brief(away=team("AAA"), home=team("BBB")))  # no leaders, no watch


def test_centred_places_the_ink_in_the_middle():
    base = Image.new("RGBA", (200, 300), (0, 0, 0, 255))
    brief._centred(base, 100, 200, lambda d: d.rectangle((5, 0, 24, 9), fill=(255, 255, 255, 255)))
    white = base.getchannel("R").getbbox()  # the background is black: only the box is lit
    assert white == (90, 145, 110, 155)  # 20x10 box centred in x and in rows 100-200
