"""Download every NHL team logo (SVG) and save it as a 128x128 PNG emoji image.

Usage: uv sync --extra logos && uv run python scripts/fetch_logos.py [out_dir]
Writes data/logos/{ABBR}.png by default. Requires the system cairo library.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx

from vezina.nhl.teams import TEAMS

SIZE = 128
MAX_BYTES = 256 * 1024  # Discord's custom emoji upload limit
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data" / "logos"


def svg_to_png(svg: bytes, size: int = SIZE) -> bytes:
    """Render an SVG to a size x size PNG; aspect ratio kept, transparent padding."""
    import cairosvg  # pyright: ignore[reportMissingImports]  # optional "logos" extra

    return cairosvg.svg2png(bytestring=svg, output_width=size, output_height=size)


def fetch_all(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        for team in TEAMS:
            response = client.get(team.logo_url)
            response.raise_for_status()
            png = svg_to_png(response.content)
            if len(png) >= MAX_BYTES:
                raise ValueError(f"{team.abbrev} logo is {len(png)} bytes, over the emoji limit")
            (out_dir / f"{team.abbrev}.png").write_bytes(png)
            print(f"{team.abbrev}: {len(png)} bytes")


if __name__ == "__main__":
    fetch_all(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT)
