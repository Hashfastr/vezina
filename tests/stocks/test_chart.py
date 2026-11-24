import io
from datetime import UTC, datetime, timedelta

from PIL import Image

from vezina.stocks import chart

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def test_render_any_history_length(tmp_path):
    for n in (1, 2, 30):
        history = [(T0 + timedelta(days=i), 5 + i % 4) for i in range(n)]
        png = chart.render("CHI", "Chicago Blackhawks", (207, 10, 44), history, tmp_path / "x.png")
        with Image.open(io.BytesIO(png)) as img:
            assert img.size == (chart.WIDTH, chart.HEIGHT)


def test_dark_team_colours_are_lightened_for_the_black_background():
    r, g, b, _ = chart.line_colour((0, 32, 91))
    assert 0.2126 * r + 0.7152 * g + 0.0722 * b >= chart.MIN_LINE_LUMA - 1
    assert chart.line_colour((255, 184, 28)) == (255, 184, 28, 255)


def test_change_since_previous_price():
    assert chart.change([(T0, 5)]) == 0
    assert chart.change([(T0, 5), (T0, 8)]) == 3
