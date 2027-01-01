import struct

import pytest

from tests.scripts import load_script


def test_svg_to_png_is_square_rgba():
    try:
        pytest.importorskip("cairosvg")
    except OSError:  # cairosvg installed but system cairo library missing
        pytest.skip("cairo library unavailable")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10"><rect width="20" height="10" fill="red"/></svg>'  # noqa: E501
    png = load_script("fetch_logos").svg_to_png(svg, 64)
    assert png.startswith(b"\x89PNG")
    width, height, _depth, color_type = struct.unpack(">IIBB", png[16:26])
    assert (width, height) == (64, 64)
    assert color_type == 6  # RGBA: transparent padding around the 2:1 logo


def test_save_team_keeps_the_svg_and_writes_both_pngs(tmp_path):
    try:
        pytest.importorskip("cairosvg")
    except OSError:
        pytest.skip("cairo library unavailable")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 30 20"><rect width="30" height="20" fill="red"/></svg>'  # noqa: E501
    script = load_script("fetch_logos")
    script.save_team(tmp_path, "EDM", svg)
    assert (tmp_path / "svg" / "EDM.svg").read_bytes() == svg
    for path, side in ((tmp_path / "EDM.png", 128), (tmp_path / "large" / "EDM.png", 512)):
        width, height = struct.unpack(">II", path.read_bytes()[16:24])
        assert (width, height) == (side, side)
