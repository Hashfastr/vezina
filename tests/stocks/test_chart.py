import io
import itertools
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


def test_line_runs_to_until_at_the_last_price(tmp_path):
    history = [(T0, 3), (T0 + timedelta(days=1), 6)]
    png = chart.render("CHI", "Chicago", (255, 255, 255), history, None, T0 + timedelta(days=10))
    with Image.open(io.BytesIO(png)) as img:
        # with time on the x axis the new price (top line) covers ~90% of the width
        top_row = chart.PAD + 110
        row = img.convert("RGB").getchannel("R").crop((0, top_row, img.width, top_row + 1))
        lit = [x for x, value in enumerate(row.tobytes()) if value > 200]
        assert lit and (max(lit) - min(lit)) > 0.75 * (img.width - 2 * chart.PAD)


def test_smooth_passes_through_every_price_without_overshooting():
    knots = [(0.0, 3.0), (10.0, 5.0), (20.0, 6.0), (25.0, 4.0), (30.0, 2.0), (40.0, 4.0)]
    curve = chart.smooth(knots)
    assert curve[0] == knots[0] and curve[-1] == knots[-1]
    for x, y in knots:  # every price is on the curve
        assert any(abs(cx - x) < 1e-9 and abs(cy - y) < 1e-9 for cx, cy in curve)
    for (x0, y0), (x1, y1) in itertools.pairwise(knots):
        between = [cy for cx, cy in curve if x0 <= cx <= x1]
        assert min(y0, y1) - 1e-9 <= min(between) and max(between) <= max(y0, y1) + 1e-9
    flat = chart.smooth([(0.0, 4.0), (5.0, 4.0), (9.0, 4.0)])
    assert {y for _, y in flat} == {4.0}  # a flat price stays flat
    assert chart.smooth([(0.0, 1.0), (1.0, 2.0)]) == [(0.0, 1.0), (1.0, 2.0)]
