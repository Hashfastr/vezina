import importlib.util
import struct
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fetch_logos.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("fetch_logos", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_svg_to_png_is_square_rgba():
    try:
        pytest.importorskip("cairosvg")
    except OSError:  # cairosvg installed but system cairo library missing
        pytest.skip("cairo library unavailable")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10"><rect width="20" height="10" fill="red"/></svg>'  # noqa: E501
    png = _load_script().svg_to_png(svg, 64)
    assert png.startswith(b"\x89PNG")
    width, height, _depth, color_type = struct.unpack(">IIBB", png[16:26])
    assert (width, height) == (64, 64)
    assert color_type == 6  # RGBA: transparent padding around the 2:1 logo
