"""Which links in a message Discord makes clickable. Pure.

Discord renders no link inside code (`inline` spans and ``` blocks), and a
defanged link (hxxps://, evil[.]com, evil(dot)com) is no link at all: that is
how members quote a scam to warn others ("is `https://evil.com` a scam?").
`clickable_text` blanks out both, so the link checks can tell posting a link
(quarantine) from quoting one (delete and report).
"""

from __future__ import annotations

import re

from vezina.moderation.unmask import extract_urls

# ``` blocks, `` spans, ` spans; each stops at the first matching closer
_CODE = re.compile(r"```.*?```|``.*?``|`[^`]*`", re.DOTALL)
_DEFANGED = re.compile(r"hxxps?|\[\.\]|\(\.\)|\{\.\}|[\[({]dot[\])}]|\[:\]|\[://\]", re.IGNORECASE)


def clickable_text(text: str) -> str:
    """`text` without code and without defanged words (whitespace-separated)."""
    text = _CODE.sub(" ", text)
    return " ".join(word for word in text.split() if not _DEFANGED.search(word))


def clickable_urls(text: str) -> set[str]:
    """The URLs (as `extract_urls` writes them) a reader of `text` can click."""
    return set(extract_urls(clickable_text(text)))
