import io

from PIL import Image

from vezina.games import standings_image as si
from vezina.games.brief import WIDTH
from vezina.nhl.models import parse_standings


def test_render_draws_every_division(nhl_fixture, tmp_path):
    rows = parse_standings(nhl_fixture("standings"))
    with Image.open(io.BytesIO(si.render(rows, tmp_path))) as img:  # no logos there
        assert img.format == "PNG" and img.width == WIDTH
        tall = img.height
    one_division = [r for r in rows if r.division == rows[0].division]
    with Image.open(io.BytesIO(si.render(one_division))) as img:
        assert img.height < tall / 2  # as tall as its content
    assert si.render([])  # no standings yet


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
