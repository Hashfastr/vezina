"""Download every NHL team logo (SVG, footylogos.com) and render it to PNGs.

Usage: uv sync --extra logos && uv run python scripts/fetch_logos.py [out_dir]
Requires the system cairo library. Writes, under data/logos by default:

    svg/{ABBR}.svg    the source, as downloaded (kept so the PNGs can be redrawn)
    {ABBR}.png        128x128, the team's guild emoji (under Discord's size cap)
    large/{ABBR}.png  512x512, for the images the bot draws (games.card and
                      friends): sharp at the game images' 170 px header logos

Every PNG is square: the logo centred, its shape kept, transparent padding.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx

from vezina.nhl.teams import TEAMS

SIZE = 128  # emoji
LARGE = 512  # images
MAX_BYTES = 256 * 1024  # Discord's custom emoji upload limit
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data" / "logos"


def svg_to_png(svg: bytes, size: int = SIZE) -> bytes:
    """Render an SVG to a size x size PNG; aspect ratio kept, transparent padding."""
    import cairosvg  # pyright: ignore[reportMissingImports]  # optional "logos" extra

    png = cairosvg.svg2png(bytestring=svg, output_width=size, output_height=size)
    if not isinstance(png, bytes):  # None only when writing to a file instead
        raise ValueError("cairosvg returned no PNG")
    return png


def save_team(out_dir: Path, abbrev: str, svg: bytes) -> int:
    """Write one team's SVG and both PNGs; returns the emoji PNG's size."""
    png = svg_to_png(svg, SIZE)
    if len(png) >= MAX_BYTES:
        raise ValueError(f"{abbrev} logo is {len(png)} bytes, over the emoji limit")
    for sub in ("svg", "large"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)
    (out_dir / "svg" / f"{abbrev}.svg").write_bytes(svg)
    (out_dir / f"{abbrev}.png").write_bytes(png)
    (out_dir / "large" / f"{abbrev}.png").write_bytes(svg_to_png(svg, LARGE))
    return len(png)


def fetch_all(out_dir: Path) -> None:
    headers = {"User-Agent": "Mozilla/5.0 (vezina fetch_logos)"}  # the site refuses bare clients
    with httpx.Client(timeout=30, follow_redirects=True, headers=headers) as client:
        for team in TEAMS:
            response = client.get(team.logo_url)
            response.raise_for_status()
            if "svg" not in response.headers.get("content-type", ""):
                raise ValueError(f"{team.abbrev}: {team.logo_url} is not an SVG")
            size = save_team(out_dir, team.abbrev, response.content)
            print(f"{team.abbrev}: {size} bytes")


if __name__ == "__main__":
    fetch_all(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT)
