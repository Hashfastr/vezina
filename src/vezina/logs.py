"""Logging setup: one format, and no INFO line per outgoing web request.

httpx logs every request it makes ("HTTP Request: GET https://api-web.nhle.com/...
200 OK") at INFO: polling the NHL API and feeds would bury what the bot does in
Discord (see cogs.activity). Those libraries only log warnings and errors
unless the bot itself runs at DEBUG.
"""

from __future__ import annotations

import logging

QUIET = ("httpx", "httpcore")  # one INFO/DEBUG line per HTTP request
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure(level: str | int) -> None:
    """Set up root logging at `level`: a number or a level name in any case ('info')."""
    logging.basicConfig(level=level.upper() if isinstance(level, str) else level, format=FORMAT)
    quiet = logging.getLogger().getEffectiveLevel() > logging.DEBUG
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING if quiet else logging.NOTSET)
