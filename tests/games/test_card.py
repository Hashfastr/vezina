import io

from PIL import Image, ImageDraw

from vezina.games import card
from vezina.games.card import WIDTH, circle_crop, compose, paste_logo, ruled_caption

RED = (230, 30, 30, 255)


def px(image: Image.Image, xy: tuple[int, int]) -> tuple[int, ...]:
    value = image.getpixel(xy)
    assert isinstance(value, tuple)
    return value


def test_circle_crop_is_square_and_transparent_outside_the_circle():
    wide = Image.new("RGBA", (300, 200), (10, 200, 10, 255))
    out = circle_crop(wide, 100)
    assert out.size == (100, 100) and out.mode == "RGBA"
    alpha = out.getchannel("A")
    assert alpha.getpixel((50, 50)) == 255  # centre: opaque
    for corner in ((0, 0), (99, 0), (0, 99), (99, 99)):
        assert alpha.getpixel(corner) == 0
    assert px(out, (50, 50))[:3] == (10, 200, 10)


def test_circle_crop_keeps_the_source_transparency():
    clear = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    assert circle_crop(clear, 40).getchannel("A").getextrema() == (0, 0)


def test_ruled_caption_draws_the_text_centred_with_lines_either_side():
    layer = Image.new("RGBA", (WIDTH, 200), (0, 0, 0, 0))
    bottom = ruled_caption(ImageDraw.Draw(layer), 40, "UNDERDOG WIN", 40, RED)
    assert bottom > 40
    red = [(x, y) for y in range(200) for x in range(0, WIDTH, 4) if layer.getpixel((x, y)) == RED]
    xs = [x for x, _ in red]
    assert min(xs) <= card.PAD_X + 4 and max(xs) >= WIDTH - card.PAD_X - 8  # lines reach out
    assert px(layer, (WIDTH // 2, 0))[3] == 0  # nothing above the caption
    # a gap between the lines and the text on each side, at the lines' height
    mid = max({y for _, y in red}, key=lambda y: sum(1 for _, yy in red if yy == y))
    row = [px(layer, (x, mid))[3] for x in range(WIDTH)]
    assert 0 in row[card.PAD_X + 10 : WIDTH // 2]
    assert 0 in row[WIDTH // 2 : WIDTH - card.PAD_X - 10]


def test_paste_logo_skips_a_missing_or_unreadable_file(tmp_path):
    layer = Image.new("RGBA", (200, 200))
    assert not paste_logo(layer, None, 0, 0)
    assert not paste_logo(layer, tmp_path / "nope.png", 0, 0)
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a png")
    assert not paste_logo(layer, bad, 0, 0)
    good = tmp_path / "good.png"
    Image.new("RGBA", (10, 10), RED).save(good)
    assert paste_logo(layer, good, 5, 5, 50) and layer.getpixel((20, 20)) == RED


def test_compose_crops_to_the_content_and_draws_the_footer_last():
    calls: list[str] = []

    def section(name: str, height: float):
        def draw(_d, _l, y: float) -> float:
            calls.append(name)
            return y + height

        return draw

    png = compose([section("a", 100), section("b", 50)], (200, 0, 0), (0, 0, 200))
    with Image.open(io.BytesIO(png)) as img:
        short = img.size
    png = compose([section("a", 100)], (200, 0, 0), (0, 0, 200), footer=section("f", 80))
    with Image.open(io.BytesIO(png)) as img:
        footed = img.size
    assert calls == ["a", "b", "a", "f"]
    assert short[0] == footed[0] == WIDTH
    assert short[1] == 44 + 100 + 60 + 50 + 44
    assert footed[1] == 44 + 100 + 60 + 80 + 44


def test_fit_trimmed_cuts_the_margin_and_keeps_the_shape():
    padded = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    padded.paste(Image.new("RGBA", (40, 20), RED), (30, 40))
    out = card.fit_trimmed(padded, 80)
    assert out.size == (80, 80)
    assert out.getchannel("A").getbbox() == (0, 20, 80, 60)  # 2:1, full width, centred


def test_paste_logo_trimmed_fills_the_square(tmp_path):
    path = tmp_path / "logo.png"
    padded = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    padded.paste(Image.new("RGBA", (50, 50), RED), (25, 25))
    padded.save(path)
    layer = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    assert paste_logo(layer, path, 0, 0, 100, trim=True)
    assert layer.getchannel("A").getbbox() == (0, 0, 100, 100)
    assert not paste_logo(layer, tmp_path / "missing.png", 0, 0, 100, trim=True)


def test_compose_centres_the_invite_on_the_image_not_the_shifted_content():
    """centre=True shifts the sections as a block; the invite under them is
    centred on the whole image regardless."""

    def narrow(d, _l, y: float) -> float:  # content hugging the left edge
        d.rectangle((card.PAD_X, y, card.PAD_X + 200, y + 40), fill=(255, 255, 255, 255))
        return y + 40

    invite = card.Invite("", "https://discord.gg/UWJE4Jwa6t")
    png = compose([narrow], (0, 0, 0), (0, 0, 0), centre=True, invite=invite)
    with Image.open(io.BytesIO(png)) as img:
        rgb = img.convert("RGB")
        bottom = rgb.crop((0, img.height - 120, WIDTH, img.height))
        bright = [255 if v > 200 else 0 for v in range(256)]  # white ink only
        box = bottom.convert("L").point(bright).getbbox()
        top = rgb.crop((0, 44, WIDTH, 84)).convert("L").point(bright)
    assert box is not None and abs((box[0] + box[2]) / 2 - WIDTH / 2) <= 3  # image centre
    content = top.getbbox()
    assert content is not None and abs((content[0] + content[2]) / 2 - WIDTH / 2) <= 3
    assert compose([narrow], (0, 0, 0), (0, 0, 0)) != png  # no invite: none drawn
