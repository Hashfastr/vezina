"""Logging setup: one format, no INFO line per outgoing web request, no secrets.

httpx logs every request it makes ("HTTP Request: GET https://api-web.nhle.com/...
200 OK") at INFO: polling the NHL API and feeds would bury what the bot does in
Discord (see cogs.activity). Those libraries only log warnings and errors
unless the bot itself runs at DEBUG.

discord.py's DEBUG lines carry secrets: webhook and interaction URLs with their
tokens and request/response bodies (discord.http, discord.webhook), and every
gateway event with members' message text (discord.gateway). Those loggers stay
at INFO even when the bot runs at DEBUG.

A bet link's token is a secret (vezina.web.links), but a log line can show
one: a member's link moderation names (defanged), the request line
aiohttp.server logs at ERROR for a malformed request (a path, no host).
`BetTokenFilter`, on every handler, hides them in each record, its traceback
too (vezina.web.links mask_tokens; mask_path_tokens for the web server's
REQUEST_LOGGERS); the rest of the record stays as it was.
"""

from __future__ import annotations

import logging

from vezina.web import links

QUIET = ("httpx", "httpcore")  # one INFO/DEBUG line per HTTP request
SECRET = ("discord.http", "discord.webhook", "discord.gateway")  # tokens, payloads at DEBUG
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
REQUEST_LOGGERS = ("aiohttp.server", "aiohttp.access")  # log a request's path


_TRACEBACKS = logging.Formatter()  # formats a record's traceback as the handlers do


class BetTokenFilter(logging.Filter):
    """Hides the bet link tokens (links.mask_tokens: [web] `public_url`'s;
    a REQUEST_LOGGERS record's token-shaped paths too) in a record's message,
    traceback and stack: on a handler, it sees every logger's records. Never
    drops a record nor raises (one it can't read is left as it is)."""

    def __init__(self, public_url: str) -> None:
        super().__init__()
        self.public_url = public_url

    def masked(self, text: str, logger: str) -> str:
        text = links.mask_tokens(text, self.public_url)
        return links.mask_path_tokens(text) if logger in REQUEST_LOGGERS else text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            masked = self.masked(message, record.name)
            if masked != message:
                record.msg, record.args = masked, None
            if record.exc_info and not record.exc_text:
                record.exc_text = _TRACEBACKS.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = self.masked(record.exc_text, record.name)
            if record.stack_info:
                record.stack_info = self.masked(record.stack_info, record.name)
        except Exception:  # a log line is never lost to this
            pass
        return True


def configure(level: str | int, public_url: str = "") -> None:
    """Set up root logging at `level`: a number or a level name in any case
    ('info'); with [web] `public_url`, every handler hides bet link tokens
    (`BetTokenFilter`)."""
    logging.basicConfig(level=level.upper() if isinstance(level, str) else level, format=FORMAT)
    if public_url:
        for handler in logging.getLogger().handlers:
            if not any(isinstance(f, BetTokenFilter) for f in handler.filters):
                handler.addFilter(BetTokenFilter(public_url))
    root = logging.getLogger().getEffectiveLevel()
    quiet = root > logging.DEBUG
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING if quiet else logging.NOTSET)
    for name in SECRET:
        # never below INFO; above it the root level applies
        logging.getLogger(name).setLevel(logging.INFO if root < logging.INFO else logging.NOTSET)
