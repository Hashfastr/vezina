"""The bet page's HTML at /<token> (vezina-ojs.5, .6): a shell whose script,
static/page.js, draws the slip (or the bet placed from it) from the link's
state, embedded in the shell as JSON so the page draws without a first
request; its styles are static/style.css.

Nothing inline runs: the app's CSP (default-src 'self') allows only the
files under /static/. The embedded state is a <script type="application/json">
element, data a browser never runs; `embedded_json` escapes what would let
it end that element early (a member's name is theirs to choose).
"""

from __future__ import annotations

import json
from typing import Any

STATE_ID = "bet-state"  # the embedded state's element (page.js reads it)
# the live region page.js says things through: outside #page, which it draws
# anew, so a screen reader has it before its text changes
ANNOUNCE_ID = "announce"
TITLE = "Hock(b)et(ting)"  # the page's title (page.js T.title, vezina-kv6)

SHELL = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<link rel="stylesheet" href="/static/style.css">
<script type="application/json" id="{state_id}">{data}</script>
<script src="/static/page.js" defer></script>
</head>
<body>
<main id="page" class="page">
<noscript><p>The bet page needs JavaScript. Use <code>/bet</code> on Discord instead.</p></noscript>
</main>
<p id="{announce_id}" class="visually-hidden" role="status"></p>
</body>
</html>
"""

# what HTML would read inside the <script> element, as JSON escapes
_HTML_ESCAPES = str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"})


def embedded_json(data: Any) -> str:
    """`data` as JSON safe inside a <script> element: no "<", ">" or "&"
    (ASCII only, so no line separator either)."""
    return json.dumps(data, separators=(",", ":")).translate(_HTML_ESCAPES)


def html(data: dict[str, Any]) -> str:
    """The page with `data` embedded: {"state": the link's state (api
    state_json)} or {"error": why there is none, member-facing}."""
    return SHELL.format(
        title=TITLE, state_id=STATE_ID, announce_id=ANNOUNCE_ID, data=embedded_json(data)
    )
