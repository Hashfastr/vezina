"""Links nested in a link: an open redirect's destination. Pure.

`nested_urls` reads the links a link carries: in its query's values and in
its path from a scheme on (`google.com/url?q=https://evil.com`,
`web.archive.org/web/2020/https://evil.com`), percent-decoded a layer at a
time; a known redirect's destination without a scheme too
(`google.com/url?q=evil.com/x`, `google.com/amp/s/evil.com/x`). At most
NESTED_MAX links, NESTED_DEPTH layers deep: `nests_too_many` tells when a link
carries more (decoys hiding the real destination; the message goes,
vezina.moderation.security's `too_many_links`). VirusTotal checks the nested
links too (vezina.moderation.virustotal), and the link detectors read them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import parse_qsl, unquote, urlsplit

from vezina.moderation.unmask import (
    DISCORD_SIGNATURE_PARAMS,
    MAX_DECODES,
    extract_urls,
    host_of,
    is_discord_attachment,
    renormalise_url,
)

NESTED_MAX = 5  # nested links read out of one link
NESTED_DEPTH = 3  # a redirect to a redirect to ...: unwrapped this many layers

# Query parameters naming an open redirect's destination, read even when it is
# written without a scheme (`?u=evil.com/login`); `q` only on a redirect page
# (`google.com/url?q=`, `youtube.com/redirect?q=`): elsewhere it is a search.
REDIRECT_PARAMS = frozenset({"url", "u"})
REDIRECT_PAGE_PARAMS = frozenset({"q"})
REDIRECT_PAGES = frozenset({"/url", "/redirect"})
AMP_PREFIX = "/amp/s/"  # google.com/amp/s/<host>/<path>: Google's copy of https://<host>/<path>


_SCHEMED = re.compile(r"https?://", re.IGNORECASE)


def _schemed_urls(text: str, keep_signatures: bool = False, cap: int = NESTED_MAX) -> list[str]:
    """The schemed links in `text` (at most `cap`), percent-decoded a layer at
    a time (up to MAX_DECODES) until some show (`https%253A%252F%252F...`)."""
    for _ in range(MAX_DECODES + 1):
        if urls := extract_urls(text, cap, schemed_only=True, keep_signatures=keep_signatures):
            return urls
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return []


# a destination written without a scheme: a host (letters for its TLD) up to
# its port, path, query or fragment
_BARE_TARGET = re.compile(
    r"(?P<host>[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})(?:[:/?#]|$)", re.IGNORECASE
)


def _bare_target(text: str, keep_signatures: bool = False) -> list[str]:
    """A redirect's destination written without a scheme, read as
    `extract_urls` reads one (`evil.com/login`, `www.evil.com`: not a bare
    `evil.com`), percent-decoded a layer at a time up to MAX_DECODES."""
    for _ in range(MAX_DECODES + 1):
        if (target := _BARE_TARGET.match(text)) is not None:
            # the target itself, not a link later on
            urls = extract_urls(text, 1, keep_signatures=keep_signatures)
            return urls if urls and host_of(urls[0]) == target["host"].lower() else []
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return []


def _carried_urls(url: str, keep_signatures: bool = False, cap: int = NESTED_MAX) -> list[str]:
    """The links `url` itself carries (about `cap`): in its query's values, and
    in its path from a scheme on (with the query: `web.archive.org/web/2020/https://...`).
    Only a known redirect's destination is read without a scheme: a value of
    REDIRECT_PARAMS (REDIRECT_PAGE_PARAMS on REDIRECT_PAGES), and the path of
    Google's AMP copy after AMP_PREFIX."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return []
    # deduplicated before the cap: six copies of one decoy are one link, so
    # they can't fill the cap ahead of the real destination
    found: dict[str, None] = {}
    query = f"?{parts.query}" if parts.query else ""
    path = parts.path
    for _ in range(MAX_DECODES + 1):
        if (scheme := _SCHEMED.search(path)) is not None:
            found.update(
                dict.fromkeys(_schemed_urls(path[scheme.start() :] + query, keep_signatures, cap))
            )
            break
        decoded = unquote(path)
        if decoded == path:
            if path.lower().startswith(AMP_PREFIX):
                found.update(
                    dict.fromkeys(_bare_target(path[len(AMP_PREFIX) :] + query, keep_signatures))
                )
            break
        path = decoded
    redirects = REDIRECT_PARAMS
    if parts.path.rstrip("/").lower() in REDIRECT_PAGES:
        redirects |= REDIRECT_PAGE_PARAMS
    for name, value in parse_qsl(parts.query):
        if len(found) >= cap:
            break
        found.update(
            dict.fromkeys(
                _schemed_urls(value, keep_signatures, cap)
                or (_bare_target(value, keep_signatures) if name.lower() in redirects else [])
            )
        )
    return list(found)


def nested_urls(url: str, *, keep_signatures: bool = False) -> list[str]:
    """The links nested in `url` (an open redirect's destination,
    `google.com/url?q=https://evil.com`), normalised like
    `unmask.extract_urls`, those nested in them too (NESTED_DEPTH layers), at
    most NESTED_MAX; never `url` itself. `keep_signatures`: Discord CDN links
    keep their signature."""
    return _nested(url, keep_signatures, NESTED_MAX, NESTED_DEPTH)


def nests_too_many(url: str) -> bool:
    """Whether `url` carries a link `nested_urls` doesn't read: past
    NESTED_MAX links or NESTED_DEPTH layers (decoys or extra redirects hiding
    the real destination). A read one link and one layer longer finds it."""
    read = _nested(url, False, NESTED_MAX, NESTED_DEPTH)
    longer = _nested(url, False, NESTED_MAX + 1, NESTED_DEPTH + 1)
    return not set(longer) <= set(read)


def _nested(url: str, keep_signatures: bool, cap: int, depth: int) -> list[str]:
    """`nested_urls` reading at most `cap` links, `depth` layers deep."""
    nested: dict[str, None] = {}
    layer = [url]
    for _ in range(depth):
        next_layer = []
        for outer in layer:
            for found in _carried_urls(outer, keep_signatures, cap):
                if found != url and found not in nested and len(nested) < cap:
                    nested[found] = None
                    next_layer.append(found)
        layer = next_layer
    return list(nested)


def nested_signed_cdn_urls(url: str) -> dict[str, str]:
    """The signed Discord CDN links nested in `url`
    (`google.com/url?q=https%3A%2F%2Fcdn.discordapp.com%2F...%3Fex%3D...`), like
    `unmask.signed_cdn_urls`: each as `nested_urls` writes it (unsigned) -> as
    carried (signed). Only a whole signature: one cut short (`&is=&hm=` read as
    the redirect's own parameters) gets Discord's error page, as unsigned."""
    signed: dict[str, str] = {}
    for found in nested_urls(url, keep_signatures=True):
        if not is_discord_attachment(found):
            continue
        params = {name for name, _ in parse_qsl(urlsplit(found).query, keep_blank_values=True)}
        if not params >= DISCORD_SIGNATURE_PARAMS:
            continue
        if (unsigned := renormalise_url(found)) is not None and unsigned != found:
            signed[unsigned] = found
    return signed


def with_nested_urls(urls: Iterable[str]) -> list[str]:
    """`urls`, each followed by its `nested_urls`, deduplicated."""
    every: dict[str, None] = {}
    for url in urls:
        every[url] = None
        every.update(dict.fromkeys(nested_urls(url)))
    return list(every)
