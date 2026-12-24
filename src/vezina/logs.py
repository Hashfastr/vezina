"""Logging setup: one format, no INFO line per outgoing web request, no secrets.

httpx logs every request it makes ("HTTP Request: GET https://api-web.nhle.com/...
200 OK") at INFO: polling the NHL API and feeds would bury what the bot does in
Discord (see cogs.activity). Those libraries only log warnings and errors
unless the bot itself runs at DEBUG.

discord.py's DEBUG lines carry secrets: webhook and interaction URLs with their
tokens and request/response bodies (discord.http, discord.webhook), and every
gateway event with members' message text (discord.gateway). Those loggers stay
at INFO even when the bot runs at DEBUG.
"""

from __future__ import annotations

import logging

QUIET = ("httpx", "httpcore")  # one INFO/DEBUG line per HTTP request
SECRET = ("discord.http", "discord.webhook", "discord.gateway")  # tokens, payloads at DEBUG
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure(level: str | int) -> None:
    """Set up root logging at `level`: a number or a level name in any case ('info')."""
    logging.basicConfig(level=level.upper() if isinstance(level, str) else level, format=FORMAT)
    root = logging.getLogger().getEffectiveLevel()
    quiet = root > logging.DEBUG
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING if quiet else logging.NOTSET)
    for name in SECRET:
        # never below INFO; above it the root level applies
        logging.getLogger(name).setLevel(logging.INFO if root < logging.INFO else logging.NOTSET)
