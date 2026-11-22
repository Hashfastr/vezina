from vezina.services.text import clip, join_lines


def test_clip():
    assert clip("short", 10) == "short"
    assert clip("x" * 600, 500) == "x" * 499 + "…"


def test_join_lines_fits_the_limit():
    text = join_lines([f"line {i}" for i in range(1000)], limit=100)
    assert len(text) <= 100 and text.endswith("more")
