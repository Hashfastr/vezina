"""Moderation log: one short line per event in #mod-log, and every event (with
more detail) as JSON Lines on disk for later lookback.

- `format`: the #mod-log lines (pure).
- `journal`: the JSON Lines file (`[modlog] path`, default next to the database).
- `cogs.modlog`: the listeners and the batched #mod-log poster.

Other features log through `record`, which works with or without the cog
loaded (tests, or a bot whose #mod-log is missing); it hides bet link tokens
(vezina.web.links mask_tokens) in the line and the journal's text.
"""

from __future__ import annotations

from typing import Any

from vezina.services.cogs import loaded_cog
from vezina.web import links

COG_NAME = "ModLog"


def _tokens_hidden(value: Any, public_url: str) -> Any:
    """`value` with the bet link tokens in its text hidden (links.mask_tokens):
    a string, or those in a list, tuple (journaled as a list) or dict."""
    if isinstance(value, str):
        return links.mask_tokens(value, public_url)
    if isinstance(value, list | tuple):
        return [_tokens_hidden(v, public_url) for v in value]
    if isinstance(value, dict):
        return {k: _tokens_hidden(v, public_url) for k, v in value.items()}
    return value


def record(bot: Any, kind: str, line: str | None = None, **data: Any) -> bool:
    """Journal an event (kind + data) and queue `line` for #mod-log, bet link
    tokens hidden in both (a link VirusTotal flagged, say). Returns whether
    the line was queued (False: no ModLog cog, so the caller may post it
    itself)."""
    public_url = getattr(getattr(getattr(bot, "config", None), "web", None), "public_url", "")
    if isinstance(public_url, str) and public_url:
        line = _tokens_hidden(line, public_url)
        data = _tokens_hidden(data, public_url)
    journal = getattr(bot, "journal", None)
    if journal is not None:
        journal.write(kind, line=line, **data)
    if line is None:
        return False
    queue = getattr(loaded_cog(bot, COG_NAME), "queue", None)
    if not callable(queue):
        return False
    queue(line)
    return True
