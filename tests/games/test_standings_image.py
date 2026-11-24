import io

from PIL import Image

from vezina.games import standings_image as si
from vezina.games.brief import WIDTH
from vezina.nhl.models import parse_standings


def test_render_draws_one_image_per_division(nhl_fixture, tmp_path):
    rows = parse_standings(nhl_fixture("standings"))
    images = si.render(rows, tmp_path)  # no logos there
    assert [d for d, _ in images] == ["Atlantic", "Metropolitan", "Central", "Pacific"]
    sizes = set()
    for _, png in images:
        with Image.open(io.BytesIO(png)) as img:
            assert img.format == "PNG" and img.width < WIDTH  # trimmed to the table
            sizes.add(img.size)
            # only a MARGIN of background around the ink: the corners are background
            rgb = img.convert("RGB")
            assert rgb.getpixel((2, 2)) == rgb.getpixel((img.width - 3, 2)) == (0, 0, 0)
    assert len(sizes) == 1  # same layout and font size for every division
    assert si.render([]) == []
    assert si.filename("Metropolitan") == "standings-metropolitan.png"


def test_cells_and_size_fit(nhl_fixture):
    rows = parse_standings(nhl_fixture("standings"))
    first = rows[0]
    row = si.cells(first)
    assert len(row) == len(si.HEADERS)
    assert row[1] == first.abbrev and row[6] == str(first.points)
    table = [si.HEADERS, *(si.cells(r) for r in rows)]
    size = si.table_size([table], WIDTH - 2 * 48)
    logo = round(size * 1.15)
    assert sum(si._widths(table, size, logo)) + si.GAP * 9 <= WIDTH - 2 * 48 or size == 14
