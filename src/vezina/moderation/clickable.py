"""Which links in a message Discord makes clickable. Pure.

Discord links only what is written with its scheme ("https://evil.com", plain,
`<url>` or masked `[label](url)`): never a bare "evil.com/x" or "www.evil.com",
nothing inside code (`inline` spans and ``` blocks; an escaped backtick "\\`"
opens no code span), and no defanged link (hxxps://, evil[.]com, evil(dot)com,
https[:]//): that is how members quote a scam to warn others ("is
`https://evil.com` a scam?"). A defang marker only defangs the link whose
scheme or host it is in: "https://evil.com/?hxxp" and "[hxxp](https://evil.com)"
stay clickable, and so does "https://x[.]y@evil.com" (that host is evil.com).
A link runs as written: a backtick in it opens no code span, and a "\\"
escape in it is read both as written (a browser's "/") and dropped
("https://evil.com\\@nhl.com" is evil.com and nhl.com).

    clickable_text(text) -> str
        `text` without code and defanged links, so the link checks can tell
        posting a link (quarantine) from quoting one (delete and report).
    clickable_urls(text) -> list[str]
        The URLs (as `unmask.extract_urls` writes them) a reader can click.
    clickable_hostnames(text) -> frozenset[str]
        The hosts `unmask.extract_hostnames` reads in those URLs (their own,
        and any inside their path or query: a redirect's target), never one
        named bare ("evil.com is down").
    refang(text) -> str
        `text` with the dot and colon markers read back ("evil[.]com" ->
        "evil.com"); hxxp is left to `unmask`, which reads it as http.
    not_clickable(named) -> str
        Why a link the detectors found can't be clicked, in a report's reason.
"""

from __future__ import annotations

import re
from bisect import bisect_left

from vezina.moderation.unmask import (
    MARKDOWN_OPENER,
    extract_hostnames,
    extract_urls,
    space_readings,
)

# a found link's reason when it isn't clickable: named without its scheme, or quoted
NAMED = "named, not a clickable link"
QUOTED = "quoted: in code or defanged"

# Read left to right as Discord's markdown reads it (`_drop_code`): a link
# (group 1) runs to whitespace or "<" as written, escapes and backticks in it
# included; a "\"-escaped punctuation character (group 2) is shown as itself
# and opens no code span; a run of backticks (group 3) may open one.
_LINK_ESCAPE_OR_BACKTICKS = re.compile(r"(https?://[^\s<]+)|\\([^0-9A-Za-z\s])|(`+)", re.IGNORECASE)
_ESCAPE = re.compile(r"\\([^0-9A-Za-z\s])")
_BACKTICKS = re.compile(r"`+")
# Markers members write in a link to break it: "." as [.] (.) {.} [dot] (dot)
# {dot}; ":" or "://" as [:] [://] (group 1: what they stand for).
_DEFANG_MARKERS = r"\[\.\]|\(\.\)|\{\.\}|[\[({]dot[\])}]|\[(:|://)\]"
_DEFANGED_PUNCTUATION = re.compile(_DEFANG_MARKERS, re.IGNORECASE)
_DEFANGED = re.compile(rf"hxxps?|{_DEFANG_MARKERS}", re.IGNORECASE)
_LINK_SCHEME = re.compile(r"https?://", re.IGNORECASE)  # what Discord links
_AUTHORITY_END = re.compile(r"[/?#\\]")
# The scheme (with any separator, defanged or not) and host of a link written
# without a real one: "hxxps://evil.com", "https[://]evil.com", "evil[.]com".
_LINK_HEAD = re.compile(r"(?:[^\s/?#\\]*?(?:\[:\]|\[://\]|:)[/\\]{0,2})?[^\s/?#\\]*")


def _host_is_defanged(link: str, scheme_end: int) -> bool:
    """Whether the host of `link` (a real "https://..." link, its scheme
    ending at `scheme_end`) holds a defang marker."""
    rest = link[scheme_end:].lstrip("/\\")
    end = m.start() if (m := _AUTHORITY_END.search(rest)) else len(rest)
    host = rest[:end].rpartition("@")[2]  # "user@" is no part of the host
    return _DEFANGED_PUNCTUATION.search(host) is not None


def _clickable_word(word: str) -> str:
    """`word` (no whitespace) with its defanged links blanked. What comes
    before the first real scheme is judged by its head; each real scheme
    starts a link running to the next one, or (as Discord's autolink, when
    nothing before it opens markdown that could cut it short) to the end."""
    schemes = list(_LINK_SCHEME.finditer(word))
    if not schemes and not _DEFANGED.search(word):
        return word
    lead = word[: schemes[0].start()] if schemes else word
    head = m.group() if (m := _LINK_HEAD.match(lead)) else lead
    pieces = [" " if _DEFANGED.search(head) else lead]
    if schemes and not MARKDOWN_OPENER.search(lead):
        schemes = schemes[:1]
    for i, scheme in enumerate(schemes):
        stop = schemes[i + 1].start() if i + 1 < len(schemes) else len(word)
        link = word[scheme.start() : stop]
        scheme_end = scheme.end() - scheme.start()
        pieces.append(" " if _host_is_defanged(link, scheme_end) else link)
    return "".join(pieces)


def _code_end(runs: dict[int, list[int]], start: int, length: int) -> int | None:
    """Where the code span opened by `length` backticks at `start` ends, or
    None. As Discord's inline code (`(`+)([\\s\\S]*?[^`])\\1(?!`)`): the
    first later run of exactly as many backticks closes it, else one of fewer
    opening backticks is tried. `runs`: the text's backtick runs' starts by
    length."""
    for size in range(length, 0, -1):
        starts = runs.get(size, ())
        i = bisect_left(starts, start + size + 1)  # after one character of code
        if i < len(starts):
            return starts[i] + size
    return None


def _link_readings(link: str) -> str:
    """A link as written, and also with its escapes read ("\\@" as "@") when
    it has any: which one the client opens can't be told, so both are
    checked."""
    unescaped = _ESCAPE.sub(r"\1", link)
    return link if unescaped == link else f"{link} {unescaped}"


def _drop_code(text: str) -> str:
    """`text` with code spans blanked and escapes read, outside links (a
    backtick in a link opens no code span). Linear: no code span can open
    later in a run of backticks that opens none, so the rest is skipped."""
    runs: dict[int, list[int]] = {}
    for run in _BACKTICKS.finditer(text):
        runs.setdefault(run.end() - run.start(), []).append(run.start())
    pieces: list[str] = []
    pos = 0
    while m := _LINK_ESCAPE_OR_BACKTICKS.search(text, pos):
        pieces.append(text[pos : m.start()])
        pos = m.end()
        if link := m.group(1):
            pieces.append(_link_readings(link))
        elif escaped := m.group(2):
            pieces.append(escaped)
        elif (end := _code_end(runs, m.start(), pos - m.start())) is not None:
            pieces.append(" ")
            pos = end
        else:
            pieces.append(m.group())
    pieces.append(text[pos:])
    return "".join(pieces)


def _clickable_reading(text: str) -> str:
    text = _drop_code(text)
    return " ".join(w for word in text.split() if (w := _clickable_word(word).strip()))


def clickable_text(text: str) -> str:
    """`text` without code and without defanged links (words rejoined by
    single spaces), once per `unmask.space_readings` reading."""
    return " ".join(r for reading in space_readings(text) if (r := _clickable_reading(reading)))


def clickable_urls(text: str) -> list[str]:
    """The URLs (as `extract_urls` writes them) a reader of `text` can click:
    written with their scheme, outside code, not defanged."""
    return extract_urls(clickable_text(text), schemed_only=True)


def clickable_hostnames(text: str) -> frozenset[str]:
    """The hostnames (as `extract_hostnames` gives them) in the URLs a reader
    of `text` can click, paths and queries included; none named bare."""
    urls = clickable_urls(text)
    return extract_hostnames(" ".join(urls)) if urls else frozenset()


def not_clickable(named: bool) -> str:
    """Why a found link isn't clickable: `named` (still there once code and
    defanged links are dropped, `clickable_text`: written without its
    scheme), else quoted (in code or defanged)."""
    return NAMED if named else QUOTED


def _refang_marker(match: re.Match[str]) -> str:
    return match.group(1) or "."


def refang(text: str) -> str:
    """`text` with its dot and colon defang markers read back (hxxp left as is)."""
    return _DEFANGED_PUNCTUATION.sub(_refang_marker, text)
