"""Member-written text the bot shows again, with no link left clickable. Pure.

Used for deleted messages in #mod-log, report excerpts in #mod-reports and
/feedback posts. `defang_links` finds every link-like thing (URLs of any
scheme, hxxp:// included; `<url>`; masked `[label](url)` links; bare domains
like evil.com/x) and writes every dot in it as "[.]":

    code=True   each link in an inline code span: `https://evil[.]com/x`
    code=False  no code spans; ":" is also written "[:]" so Discord can't
                autolink it: https[:]//evil[.]com/x

A masked link shows its label and then its (defanged) URL, never the label
alone. The rest of the text is escaped so it can't form a link, a mention or
a code span of its own (backslash, backtick, brackets, "<", "|"), and
@everyone/@here are broken. Since "|" is escaped everywhere (as %7C inside
code spans), the result can sit inside a ||spoiler||. Runs in linear time.
"""

from __future__ import annotations

import re

# Browsers read the ideographic, fullwidth, halfwidth and small full stops and
# the one dot leader as "." in hosts (also vezina.moderation.unmask).
DOTS = ".\u3002\uff0e\uff61\ufe52\u2024"
_DOT_TO_DEFANGED = str.maketrans(dict.fromkeys(DOTS, "[.]"))
DOT_TO_PLAIN = str.maketrans(dict.fromkeys(DOTS[1:], "."))
_ESCAPE_PLAIN = str.maketrans({c: "\\" + c for c in "\\`[]<|"})
_MASS_MENTION = re.compile(r"@(?=everyone|here)")
# Inside a code span: a backtick would end it, a pipe could end a surrounding spoiler.
_CODE_SAFE = str.maketrans({"`": "%60", "|": "%7C"})

# Bounded repeats keep every pattern linear on hostile input.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}:[/\\]{2}")
_TOKEN = re.compile(
    r"\[(?P<label>[^\[\]\n]{0,256})\]\(\s{0,16}<?(?P<url>[^\s()<>\[\]]{1,2048})>?\s{0,16}\)"
    r"|(?P<word>[^\s\[]+|\[)"
    r"|(?P<space>\s+)"
)
_TRAILING = frozenset(DOTS + ",;:!?'\"*_~|>]")


def defang_url(url: str) -> str:
    """`url` with every dot (fullwidth ones too) written "[.]"."""
    return url.translate(_DOT_TO_DEFANGED)


def defang_for_code(url: str, limit: int | None = 200) -> str:
    """`url` defanged to sit in an inline code span (never a live link): no
    backtick, which would end the span; at most `limit` characters (None: all)."""
    return defang_url(url).replace("`", "")[:limit]


def _escape_plain(text: str) -> str:
    return _MASS_MENTION.sub("@\u200b", text.translate(_ESCAPE_PLAIN))


def _is_host_char(c: str) -> bool:
    return c.isalnum() or c == "-" or c in DOTS


def _is_domain(run: str) -> bool:
    """`run` (letters, digits, "-" and dots) is a domain name like evil.com."""
    labels = run.translate(DOT_TO_PLAIN).strip(".").split(".")
    if len(labels) < 2 or not all(labels):
        return False
    tld = labels[-1]
    return (tld.isalpha() and len(tld) >= 2) or tld.lower().startswith("xn--")


def _link_start(word: str) -> int | None:
    """Where the first URL or domain in `word` starts, or None."""
    scheme = _SCHEME.search(word)
    end = scheme.start() if scheme else len(word)
    i = 0
    while i < end:
        if not _is_host_char(word[i]):
            i += 1
            continue
        j = i
        while j < len(word) and _is_host_char(word[j]):
            j += 1
        if _is_domain(word[i:j]):
            return i
        i = j
    return scheme.start() if scheme else None


def _trailing_start(link: str) -> int:
    """Where the punctuation after a link (". , ) >" ...) begins."""
    end = len(link)
    unclosed = link.count(")") - link.count("(")
    while end > 0:
        c = link[end - 1]
        if c in _TRAILING:
            end -= 1
        elif c == ")" and unclosed > 0:
            unclosed -= 1
            end -= 1
        else:
            break
    return end


def _render_link(link: str, code: bool) -> str:
    if code:
        return "`" + defang_url(link).translate(_CODE_SAFE) + "`"
    return _escape_plain(defang_url(link).replace(":", "[:]"))


def _render_word(word: str, code: bool) -> str:
    start = _link_start(word)
    if start is None:
        return _escape_plain(word)
    end = start + _trailing_start(word[start:])
    if end == start:
        return _escape_plain(word)
    link = _render_link(word[start:end], code)
    return _escape_plain(word[:start]) + link + _escape_plain(word[end:])


def defang_links(text: str, *, code: bool = True) -> str:
    """`text` with every link defanged and nothing left that renders as a link
    or mention (see the module docstring)."""
    out: list[str] = []
    for m in _TOKEN.finditer(text):
        if m["space"] is not None:
            out.append(m["space"])
        elif m["word"] is not None:
            out.append(_render_word(m["word"], code))
        else:
            url = _render_link(m["url"], code)
            label = m["label"].strip()
            out.append(f"{defang_links(label, code=code)} ({url})" if label else url)
    return "".join(out)
