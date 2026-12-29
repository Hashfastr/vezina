"""Undo obfuscation before matching text against lists or scanners. Pure.

Links are read the way a browser reads them (WHATWG URL parsing): in
`hxxps://disc%6Frd-gift。com\\x` the host is discord-gift.com. A host is
percent-decoded, invisible characters (soft hyphen, zero-width, the
combining grapheme joiner, variation selectors, Hangul fillers: `is_invisible`)
are dropped, it is NFKC-normalised (fullwidth letters), dot lookalikes (U+3002, U+FF0E,
U+FF61) read as ".", lowercased (as UTS-46 non-transitional: sharp s and
final sigma kept), trailing dots and userinfo (`user@`) dropped, `xn--`
labels decoded, and numeric IPv4 forms (`0x7f.1`, `2130706433`) written as
dotted quads; `[v6]` literals are compressed. Backslashes are slashes,
`hxxp` is `http`, and a path's "." and ".." segments ("%2e" too) are
resolved. A Discord CDN link (DISCORD_CDN_HOSTS) loses its signature
(`?ex=&is=&hm=`, new each time Discord hands the link out): one file is one
URL however often it is copied. Discord serves no file without a live
signature (`ex` is when it expires, ~24 h on), so whatever fetches the file
needs the signed form (`signed_cdn_urls`).

Discord's client and Python disagree on some whitespace (NEL, the C0
separators, U+FEFF): links are read in each split (`space_readings`), so
`https://nhl.com<NEL>@evil.com/` gives both nhl.com and evil.com.

A schemed link runs to whitespace or "<" (where Discord's autolink ends),
less trailing punctuation and any ")" or "]" it doesn't open, and its host
is what follows the last "@" before the first "/", "?" or "#": in
`https://www.google.com'@evil.com/` the host is evil.com. A masked link's
target (`[label](url)`) starts a new link. Markdown can also cut a link short
(`||https://evil.com||@x.com`, `**...**`, `__...__`), so the pieces between
quotes, brackets, pipes, asterisks, underscores and tildes are read too, and
kept when they name another host; not when nothing before the run's first
scheme opens markdown: Discord links the rest of the run then
(`https://web.archive.org/web/*/https://x.com/*` is one link). A bare link
isn't autolinked, so "_", "*" and "~" don't end it (`evil.com/a_b?c_d=1`,
`x.com/_t`, `x.com/~user`): it is read whole, and the pieces they cut it into
only when they name another host. A link keeps a trailing "_", "*" or "~"
(`x.com/t_`) unless the same character opens it (`_x.com/t_`: italics).

    extract_urls(text, limit=None, *, schemed_only=False) -> list[str]
        Every URL in `text` (schemed, markdown, `<...>`, bare "evil.com/x" and
        "www.evil.com" unless `schemed_only`), as normalised
        "https://host/path?query" strings (host lowercased, IDNA/punycode;
        bare ones get https), deduplicated, in order, at most `limit` and
        never over MAX_URLS (a 4000-character message holds a few hundred at
        most). `keep_signatures`: Discord CDN links keep their signature.
    too_many_urls(text) -> bool
        Whether `text` holds more links than `extract_urls` reads (MAX_URLS):
        decoys hiding one past the cap; the moderation detectors delete such a
        message (vezina.moderation.security.TooManyLinksDetector).
    signed_cdn_urls(text) -> dict[str, str]
        The Discord CDN links in `text` that carry a signature: each as
        `extract_urls` writes it (unsigned) -> as posted (signed, otherwise
        normalised alike); the last one posted for a file.
    extract_hostnames(text) -> frozenset[str]
        Every host in URLs (the same hosts `extract_urls` reads) and bare text,
        each in its Unicode, punycode and confusable-folded forms, so a list
        entry matches however the link spells it and a homograph ("discord.com"
        spelt with a Cyrillic i, or "apple.com" spelt all in Cyrillic) folds to
        the Latin domain it imitates.
        Cached per text, so the phishing and piracy detectors share one pass.
    renormalise_url(url) -> str | None
        A URL `extract_urls` wrote (maybe an older version of it), written as
        it writes it now. URL_FORM numbers the way it writes them: stored URLs
        are rewritten when it changes (vezina.moderation.linkbans).
    fold_confusables(text) -> str
        Letters that look like Latin ones (Cyrillic, Greek, small capitals,
        IPA, dotless i, regional indicators, enclosed and stroked letters)
        become those letters, accents and invisible characters go, all
        lowercased.
    fold_word_confusables(text) -> str
        `fold_confusables` for the word lists: Cyrillic/Greek lookalikes are
        only read as Latin inside a whitespace-separated token that mixes them
        with Latin letters ("nigger" with a Cyrillic i), is a single letter
        ("n i g" with a Cyrillic i) or is mostly letters no Russian or Greek
        word uses (Cyrillic dze, shha, je); real Russian/Greek words keep their
        letters (Russian "raku" spelt in Cyrillic is not "paky").
    host_of(url) -> str | None, is_discord_attachment(url) -> bool
        A URL's host (None without one); whether it is a Discord CDN file.
    unquote_layers(text) -> str
        `text` percent-decoded up to MAX_DECODES layers.

Linear time: a single regex scanning bare domains across a whole message
backtracks quadratically on input like "a.a.a.…" (4000 chars froze the event
loop for ~0.4 s), so text is cut into tokens and each is checked with anchored
per-label patterns. Punycode encoding/decoding costs O(length x distinct
characters) (one 2000-character CJK label froze the loop for ~1 s), so labels
longer than DNS allows (63 characters) are dropped before any punycode work.
"""

from __future__ import annotations

import contextlib
import ipaddress
import re
import string
import unicodedata
from collections.abc import Iterator
from functools import lru_cache
from urllib.parse import quote, unquote, urlsplit

from vezina.services.defang import DOT_TO_PLAIN

MAX_URLS = 200  # safety bound on links read from one text
MAX_DECODES = 3  # "%2536" is "%36" is "6": unwrap a few layers
MAX_LABEL = 63  # DNS: characters in one label (a punycode label is never shorter)
MAX_HOST = 253  # DNS: characters in a whole host name
# How `extract_urls` writes a URL; bumped whenever that changes. 2: dot
# segments resolved, sharp s and final sigma kept, Discord CDN signatures dropped.
URL_FORM = 2
# Discord's attachment hosts and the query parameters signing an attachment's link
DISCORD_CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
DISCORD_SIGNATURE_PARAMS = frozenset({"ex", "is", "hm"})
# Default-ignorable characters that aren't format (Cf) ones, so neither
# dropping Cf nor dropping combining marks catches them: the combining grapheme
# joiner, Hangul fillers, Khmer inherent vowels, Mongolian free variation
# selectors and the variation selectors. They show nothing (a filler shows a
# blank), and UTS-46 maps them all to nothing: "steamcommu\u034fnlty.com" opens
# steamcommunlty.com in a browser.
IGNORABLE = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u3164\uffa0"
    + "".join(map(chr, range(0xFE00, 0xFE10)))  # VS1-VS16
    + "".join(map(chr, range(0xE0100, 0xE01F0)))  # VS17-VS256
)

# Letters that look like Latin ones. Greek/Cyrillic capitals are read before
# lowercasing (the Greek capital N's lowercase nu looks like v); escapes
# because the lookalikes are indistinguishable on screen.
_UPPER_LOOKALIKES = str.maketrans(
    "\u0391\u0392\u0393\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7"
    "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0425\u0423\u0405\u0406\u0408",
    "abrezhikmnoptyxabekmhopctxysij",
)
_CYRILLIC_GREEK = str.maketrans(
    "\u0430\u0432\u0435\u043a\u043c\u043d\u043e\u043f\u0440\u0441\u0442\u0443\u0445\u0433\u044c"
    "\u0455\u0456\u0458\u0501\u051b\u051d\u04bb\u04cf\u04af"
    "\u03b1\u03b2\u03b3\u03b5\u03b7\u03b9\u03ba\u03bd\u03bf\u03c1\u03c4\u03c5\u03c7\u03c9"
    "\u03f2\u03f3",
    "abekmhonpctyxrbsijdqwhlyabyenikvoptuxwcj",
)
# Latin letters with strokes/hooks (đ ł ø), small capitals, dotless i, script
# g, enclosed (🅰 🅝) and regional indicator (🇳) letters, by name;
# NFKD already handles accents, fullwidth, circled and mathematical letters.
_LATIN_NAME = re.compile(
    r"(?:LATIN (?:SMALL |CAPITAL )*LETTER (?:SMALL CAPITAL |DOTLESS |SCRIPT )?"
    r"|REGIONAL INDICATOR SYMBOL LETTER )([A-Z])(?: WITH .+)?$"
)
_LETTER_BLOCKS = (
    (0x00C0, 0x02B0),  # Latin-1, Latin Extended-A/B, IPA
    (0x1D00, 0x1DC0),  # phonetic extensions (small capitals)
    (0x1E00, 0x1F00),  # Latin Extended Additional
    (0x2C60, 0x2C80),  # Latin Extended-C
    (0xA720, 0xA800),  # Latin Extended-D
    (0xAB30, 0xAB70),  # Latin Extended-E
    (0x1F100, 0x1F200),  # enclosed alphanumerics, regional indicators
)


def _named_latin_letters() -> dict[int, str]:
    table: dict[int, str] = {}
    for start, stop in _LETTER_BLOCKS:
        for code in range(start, stop):
            if m := _LATIN_NAME.search(unicodedata.name(chr(code), "")):
                table[code] = m.group(1).lower()
    return table


_NAMED_LATIN = _named_latin_letters()
_LOWER_LOOKALIKES: dict[int, int | str] = {**_CYRILLIC_GREEK, **_NAMED_LATIN}
# Cyrillic/Greek lookalikes that no Russian or Greek word uses (Macedonian dze,
# Ukrainian i, je, Komi de, qa, we, shha, palochka, straight u, lunate sigma, yot):
# a token mostly made of them is a disguised Latin word.
_SUBSTITUTE_LETTERS = frozenset(
    "\u0455\u0456\u0458\u0501\u051b\u051d\u04bb\u04cf\u04af\u03f2\u03f3"
)
_TOKEN_RUN = re.compile(r"\S+")

_HXXP = re.compile(r"\bhxxp(s?)(?=:)", re.IGNORECASE)
_TRAILING = ".,!?;:'\"*_~"
# Host scanning, over text that _readable has deobfuscated and lowercased.
_HOSTISH = re.compile(r"[\w.-]+")  # split on "_" afterwards: hosts have none
_LABEL = re.compile(r"\w(?:[\w-]*\w)?")
_TLD = re.compile(r"[^\W\d][\w-]*\w")
_HOST_PIECES = re.compile(r"[^\w.-]|_")
_IPV4_PART = re.compile(r"0x[0-9a-f]{0,8}|[0-9]{1,10}")
# URL extraction, over text with only invisible characters, backslashes and hxxp fixed.
_LINK_RUN = re.compile(r"[^\s<]+")  # Discord autolinks a URL up to whitespace or "<"
# Discord's client ends a link at ECMAScript whitespace, Python at Unicode's:
# NEL and the C0 separators are Python's only, U+FEFF (a format character,
# else dropped as invisible) ECMAScript's only. See `space_readings`.
_PYTHON_ONLY_SPACE = re.compile("[\x1c-\x1f\x85]")
_JS_ONLY_SPACE = "\ufeff"
_LINK_TRAILING = _TRAILING + ">}`|"  # and markdown closing around the link
_CLOSERS = {")": "(", "]": "["}  # trailing only when the link doesn't open them
_MASKED_TARGET = "]("  # [label](url)
_URL_STOP = r"\s<>()\[\]{}\"'`|^*_~"  # where markdown may cut a link short
_TOKEN = re.compile(rf"[^{_URL_STOP}]+")
# Markdown emphasis (italics/underline, bold, strikethrough): valid URL characters,
# so a link keeps one at its end unless the same one opens right before it
_EMPHASIS = "_*~"
# a bare link ("evil.com/x") isn't autolinked, so emphasis can't cut it short:
# "_", "*" and "~" in it (a path, a query, a link token) are part of it
_BARE_TOKEN = re.compile(rf"[^{''.join(c for c in _URL_STOP if c not in _EMPHASIS)}]+")
MARKDOWN_OPENER = re.compile(rf"[{_URL_STOP}]")  # also vezina.moderation.clickable
_SCHEME = re.compile(r"(https?)://", re.IGNORECASE)
_AUTHORITY_END = re.compile(r"[/?#]")
_FORBIDDEN_HOST = re.compile(r"[\s#/:<>?@\[\]\\^|%]")
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def _percent_encoded(match: re.Match[str]) -> str:
    return quote(match.group())


def _js_spaced(text: str) -> str:
    """`text` split as ECMAScript whitespace splits it: U+FEFF a space, NEL and
    the C0 separators percent-encoded (as a browser writes them in a URL, so
    they continue a link but never make a valid host)."""
    return _PYTHON_ONLY_SPACE.sub(_percent_encoded, text.replace(_JS_ONLY_SPACE, " "))


def space_readings(text: str) -> list[str]:
    """`text` once per way a client may split it into links: as Python splits
    it (U+FEFF dropped) and, when that differs, as ECMAScript does
    (`_js_spaced`). Which one Discord's link is can't be told, so link checks
    read every one."""
    if _JS_ONLY_SPACE not in text and not _PYTHON_ONLY_SPACE.search(text):
        return [text]
    return [text.replace(_JS_ONLY_SPACE, ""), _js_spaced(text)]


def is_invisible(char: str) -> bool:
    """A format character (soft hyphen, zero-width space/joiners, BOM) or
    another IGNORABLE one: nothing a reader sees, and nothing in a host."""
    return char in IGNORABLE or unicodedata.category(char) == "Cf"


def _drop_invisible(text: str) -> str:
    """`text` without invisible characters (`is_invisible`)."""
    if text.isascii():
        return text
    return "".join(c for c in text if not is_invisible(c))


def _decompose(text: str) -> str:
    """NFKD without accents, other marks or invisible characters. Marks by
    category, not combining class: enclosing ones (U+20DD, a circle drawn round
    the letter before it) have class 0, and kept they'd split a word."""
    text = unicodedata.normalize("NFKD", _drop_invisible(text))
    return "".join(
        c
        for c in text
        if not unicodedata.combining(c) and unicodedata.category(c) not in ("Mn", "Me")
    )


def _fold_all(text: str) -> str:
    return text.translate(_UPPER_LOOKALIKES).casefold().translate(_LOWER_LOOKALIKES)


def fold_confusables(text: str) -> str:
    """`text` lowercased with lookalike letters as the Latin letters they imitate,
    accents and invisible characters dropped: "🇳🇮🇬" (regional indicators) -> "nig"."""
    if text.isascii():
        return text.casefold()
    return _fold_all(_decompose(text))


def _is_cyrillic_greek(char: str) -> bool:
    return 0x0370 <= ord(char) < 0x0530


def _disguised_latin(token: str) -> bool:
    """Whether a token's Cyrillic/Greek letters stand in for Latin ones: it mixes
    them with Latin letters, is a single letter, or is mostly substitutes."""
    foreign = [c for c in token if c.isalpha() and _is_cyrillic_greek(c)]
    if not foreign:
        return False
    if any((c.isascii() and c.isalpha()) or ord(c) in _NAMED_LATIN for c in token):
        return True  # mixed script
    if len(foreign) == 1 and sum(c.isalpha() for c in token) == 1:
        return True  # a lone letter, as in "n i g" with a Cyrillic i
    substitutes = sum(c.casefold() in _SUBSTITUTE_LETTERS for c in foreign)
    return 2 * substitutes >= len(foreign)


def _fold_word_token(match: re.Match[str]) -> str:
    token = match.group()
    if _disguised_latin(token):
        return _fold_all(token)
    return token.casefold().translate(_NAMED_LATIN)


def fold_word_confusables(text: str) -> str:
    """`fold_confusables` reading Cyrillic/Greek lookalikes as Latin only in
    tokens that disguise a Latin word (see module docstring)."""
    if text.isascii():
        return text.casefold()
    # NFKD first: fullwidth and mathematical letters become ASCII and count as Latin
    return _TOKEN_RUN.sub(_fold_word_token, _decompose(text))


def _tidy(text: str) -> str:
    return unicodedata.normalize("NFKC", _drop_invisible(text)).translate(DOT_TO_PLAIN)


# UTS-46 non-transitional processing (browsers' "domain to ASCII") keeps sharp
# s (U+00DF; capital U+1E9E maps to it) and final sigma (U+03C2), where
# casefolding reads them as "ss" and sigma: "stra\u00dfe.de" is xn--strae-oqa.de,
# not strasse.de.
_KEPT_CASE = {"\u00df": "\u00df", "\u1e9e": "\u00df", "\u03c2": "\u03c2"}


def _fold_host_case(text: str) -> str:
    """`text` casefolded as a browser lowercases a host (sharp s and final
    sigma kept)."""
    if text.isascii():
        return text.lower()
    return "".join(_KEPT_CASE.get(c) or c.casefold() for c in text)


def _decode_host(raw: str) -> str:
    """A host as a browser reads it: percent-decoded, NFKC, dot lookalikes as
    ".", lowercased, no trailing dots, `xn--` labels decoded to Unicode."""
    host = _tidy(raw)
    for _ in range(MAX_DECODES):
        decoded = unquote(host)
        if decoded == host:
            break
        host = _tidy(decoded)
    labels = _dns_labels(_fold_host_case(host).strip("."))
    return ".".join(_from_punycode(label) for label in labels)


def _dns_labels(host: str) -> list[str]:
    """The labels of `host` that can form a DNS name: those after the last one
    over MAX_LABEL characters, then at most MAX_HOST characters from the right
    (the registrable domain lists match on); none when only a TLD would be
    left. Bounds all later punycode work."""
    labels = host.split(".")
    kept: list[str] = []
    length = -1  # no dot before the first label
    for label in reversed(labels):
        length += len(label) + 1
        if len(label) > MAX_LABEL or (kept and length > MAX_HOST):
            return kept[::-1] if len(kept) > 1 else []
        kept.append(label)
    return labels


def _from_punycode(label: str) -> str:
    if not label.startswith("xn--") or len(label) > MAX_LABEL:
        return label
    try:
        return _fold_host_case(label[4:].encode("ascii").decode("punycode"))
    except (UnicodeError, ValueError):
        return label


def _to_ascii(host: str) -> str:
    """IDNA (punycode) form: non-ASCII labels as `xn--...`."""
    labels = []
    for label in host.split("."):
        if not label.isascii() and len(label) <= MAX_LABEL:
            with contextlib.suppress(UnicodeError):
                label = "xn--" + label.encode("punycode").decode("ascii")
        labels.append(label)
    return ".".join(labels)


def _ipv4(host: str) -> str | None:
    """`host` as a dotted quad when it is a numeric IPv4 address in any form a
    browser accepts (decimal, hex `0x`, octal `0`-prefixed, 1 to 4 parts)."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4 or not all(_IPV4_PART.fullmatch(p) for p in parts):
        return None
    numbers = []
    for part in parts:
        if part.startswith("0x"):
            numbers.append(int(part[2:] or "0", 16))
        elif len(part) > 1 and part.startswith("0"):
            if not set(part) <= set("01234567"):
                return None
            numbers.append(int(part, 8))
        else:
            numbers.append(int(part))
    *head, last = numbers
    if any(n > 255 for n in head) or last >= 256 ** (5 - len(numbers)):
        return None
    value = sum(n << (8 * (3 - i)) for i, n in enumerate(head)) + last
    return ".".join(str(value >> shift & 255) for shift in (24, 16, 8, 0))


def host_forms(host: str) -> set[str]:
    """A decoded host in every form a list entry may use: Unicode, punycode,
    and confusable-folded (plus that folded form's punycode)."""
    host = host.strip(".")
    if (ip := _ipv4(host)) is not None:
        return {ip}
    folded = fold_confusables(host)
    return {host, _to_ascii(host), folded, _to_ascii(folded)}


def _readable(text: str) -> str:
    """The whole text deobfuscated for host scanning (paths may be mangled)."""
    text = _tidy(text)
    for _ in range(MAX_DECODES):
        if "%" not in text:
            break
        decoded = unquote(text)
        if decoded == text:
            break
        text = _tidy(decoded)
    return _fold_host_case(_HXXP.sub(r"http\1", text.replace("\\", "/")))


def _bare_hosts(token: str) -> list[str]:
    """Domains in one run of word characters, dots and hyphens: runs of valid
    labels ending at the last label that can be a TLD (same results as a
    backtracking domain regex)."""
    hosts: list[str] = []
    run: list[str] = []

    def flush() -> None:
        tld = max((i for i in range(1, len(run)) if _TLD.fullmatch(run[i].rstrip("-"))), default=0)
        if tld:
            hosts.append(".".join([*run[:tld], run[tld].rstrip("-")]))
        run.clear()

    for label in token.split("."):
        if not run:
            label = label.lstrip("-")
        if _LABEL.fullmatch(label):
            run.append(label)
        elif run and _TLD.fullmatch(label.rstrip("-")):  # "evil.com-": host ends here
            run.append(label)
            flush()
        else:
            flush()
            if _LABEL.fullmatch(label.lstrip("-")):
                run.append(label.lstrip("-"))
    flush()
    return hosts


@lru_cache(maxsize=64)
def extract_hostnames(text: str) -> frozenset[str]:
    """Hostnames in URLs, markdown links and bare domains, deobfuscated, each in
    its Unicode, punycode and confusable-folded forms, in every
    `space_readings` reading."""
    readable = _readable(text)
    readings = [readable]
    if _JS_ONLY_SPACE in text or _PYTHON_ONLY_SPACE.search(readable):
        # after percent-decoding: "%C2%85" is a NEL too
        readings.append(_js_spaced(_readable(text.replace(_JS_ONLY_SPACE, " "))))
    hosts: set[str] = set()
    for readable in readings:
        for run in _LINK_RUN.findall(readable):
            cut = ((scheme, rest) for scheme, rest in _cut_links(run) if scheme is not None)
            for _, rest in (*_autolinks(run), *cut):
                host = _authority(rest)[0]
                if host.startswith("["):
                    if (ip := _ipv6(host)) is not None:
                        hosts.add(ip)
                elif not _FORBIDDEN_HOST.search(host := _decode_host(host.rstrip(_TRAILING))):
                    hosts |= {h for h in host_forms(host) if "." in h}
        for token in _HOSTISH.findall(readable):
            for piece in token.split("_"):
                for host in _bare_hosts(piece):
                    hosts |= {h for h in host_forms(_decode_host(host)) if "." in h}
    return frozenset(hosts)


def _valid_bare_host(host: str) -> bool:
    """label(.label)+ ending in a TLD-like label, as found in plain text."""
    labels = host.split(".")
    return (
        len(labels) >= 2
        and all(_LABEL.fullmatch(label) for label in labels)
        and _TLD.fullmatch(labels[-1]) is not None
    )


def _is_port(port: str) -> bool:
    return port == "" or (port.isascii() and port.isdigit())


def _split_port(authority: str) -> tuple[str, str]:
    """(host, port) with userinfo (up to the last "@") dropped; port "" when
    absent. An IPv6 host keeps its brackets."""
    host = authority.rpartition("@")[2]
    if host.startswith("["):
        literal, close, after = host.partition("]")
        if close and (after == "" or (after[0] == ":" and _is_port(after[1:]))):
            return literal + close, after[1:]
        return host, ""
    head, colon, port = host.rpartition(":")
    if colon and _is_port(port):
        return head, port
    return host, ""


def _authority(rest: str) -> tuple[str, str, str]:
    """(host, port, path) of the text after "scheme://": the authority ends at
    the first "/", "?" or "#" (backslashes are slashes by now)."""
    rest = rest.lstrip("/")  # "https:///evil.com" is https://evil.com/
    end = m.start() if (m := _AUTHORITY_END.search(rest)) else len(rest)
    host, port = _split_port(rest[:end])
    return host, port, rest[end:]


def _ipv6(literal: str) -> str | None:
    """The address in "[v6]" as a browser writes it (compressed), or None."""
    if not (literal.startswith("[") and literal.endswith("]")) or "%" in literal:
        return None  # zone ids ("%eth0") are no URL host
    try:
        return ipaddress.IPv6Address(literal[1:-1]).compressed
    except ValueError:
        return None


def _normalise(scheme: str, rest: str, bare: bool, keep_signature: bool = False) -> str | None:
    """ "scheme://host[:port]/path?query" for the text after "scheme://", or None
    when it has no usable host. `keep_signature`: a Discord CDN link keeps it."""
    host, port, path = _authority(rest)
    if host.startswith("[") and not bare:
        if (ip := _ipv6(host)) is None:
            return None
        host = f"[{ip}]"
    else:
        host = _decode_host(host)
        if bare:  # "see:evil.com/x": the host is the last host-like piece
            host = _HOST_PIECES.split(host)[-1].lstrip("-")
            if not _valid_bare_host(host):
                return None
        elif (ip := _ipv4(host)) is not None:
            host = ip
        if not host or _FORBIDDEN_HOST.search(host):
            return None
        host = _to_ascii(host)
    if port in ("", _DEFAULT_PORTS[scheme]):
        port = ""
    path, question, query = path.partition("#")[0].partition("?")
    if host in DISCORD_CDN_HOSTS and not keep_signature:
        query = _unsigned(query)
        question = "?" if query else ""
    path = _remove_dot_segments(path) + question + query
    path = quote(path, safe=string.punctuation)  # non-ASCII percent-encoded
    return f"{scheme}://{host}{':' + port if port else ''}{path}"


def _unsigned(query: str) -> str:
    """`query` without Discord's signature parameters (DISCORD_SIGNATURE_PARAMS)."""
    kept = [p for p in query.split("&") if p.partition("=")[0] not in DISCORD_SIGNATURE_PARAMS]
    return "&".join(kept)


def renormalise_url(url: str) -> str | None:
    """`url` as `extract_urls` wrote it (maybe in an older URL_FORM), written
    as it writes it now; None when it no longer reads as a URL."""
    if (scheme := _SCHEME.match(url)) is None:
        return None
    return _normalise(scheme.group(1).lower(), url[scheme.end() :], bare=False)


def _remove_dot_segments(path: str) -> str:
    """`path` (without query) with its "." and ".." segments resolved as a
    browser resolves them (WHATWG; "%2e" is a dot too): "/x/../a" is "/a"."""
    segments = path.split("/")[1:] if path.startswith("/") else path.split("/")
    kept: list[str] = []
    for i, segment in enumerate(segments):
        dots = segment.lower().replace("%2e", ".")
        if dots == "..":
            if kept:
                kept.pop()
        elif dots != ".":
            kept.append(segment)
            continue
        if i == len(segments) - 1:
            kept.append("")  # "/a/b/.." is "/a/"
    return "/" + "/".join(kept)


def _opened(prefix: str) -> dict[str, int]:
    """How many of each emphasis character open right before a link (the end
    of `prefix`): "__**" before "x.com" opens two "_" and two "*"."""
    opening = prefix[len(prefix.rstrip(_TRAILING)) :]
    return {char: opening.count(char) for char in _EMPHASIS}


def _link_text(rest: str, opened: dict[str, int]) -> str:
    """`rest` without what ends Discord's autolink: trailing punctuation,
    emphasis characters `opened` before the link and closing parens or
    brackets it doesn't open ("(see https://x.com/a_(b))", "[https://x.com]";
    "https://[2001:db8::1]" keeps its "]"; "https://x.com/t_" its "_",
    "_https://x.com/t_" not)."""
    unopened = {close: rest.count(close) - rest.count(open_) for close, open_ in _CLOSERS.items()}
    opened = dict(opened)
    end = len(rest)
    while end:
        char = rest[end - 1]
        if char in unopened:
            if unopened[char] <= 0:
                break
            unopened[char] -= 1
        elif char in opened:
            if opened[char] <= 0:
                break
            opened[char] -= 1
        elif char not in _LINK_TRAILING:
            break
        end -= 1
    return rest[:end]


def _autolinks(run: str) -> list[tuple[str, str]]:
    """(scheme, text after "scheme://") of the links in a run of text without
    whitespace or "<": the first link runs to the end of the run, the target
    of each markdown "](" starts another."""
    links = []
    pieces = run.split(_MASKED_TARGET)
    for i, piece in enumerate(pieces):
        if not (m := _SCHEME.search(piece)):
            continue
        rest = piece[m.end() :]
        if i == 0 and len(pieces) > 1 and not _AUTHORITY_END.search(rest.lstrip("/")):
            rest = run[m.end() :]  # the authority runs past "](": "https://x.com](y)@evil.com"
        links.append((m.group(1).lower(), _link_text(rest, _opened(piece[: m.start()]))))
    return links


def _cut_links(run: str) -> Iterator[tuple[str | None, str]]:
    """The run's pieces between _URL_STOP characters: (scheme, text after
    "scheme://") for one with a link, else (None, piece) to read as bare."""
    for token in _TOKEN.findall(run):
        token = token.rstrip(_TRAILING)
        if m := _SCHEME.search(token):
            yield m.group(1).lower(), token[m.end() :]
        elif token:
            yield None, token


def _bare_url(token: str, keep_signature: bool) -> str | None:
    """A link without a scheme: "evil.com/x" or "www.evil.com"."""
    token = token.lstrip(_TRAILING)
    end = m.start() if (m := _AUTHORITY_END.search(token)) else len(token)
    has_path = token[end : end + 1] == "/" and len(token) > end + 1
    if not has_path and not token.casefold().startswith("www."):
        return None
    return _normalise("https", token, bare=True, keep_signature=keep_signature)


def _bare_end(token: str) -> str:
    """`token` less trailing punctuation; a trailing emphasis character only as
    often as it opens the token (`_evil.com/x_`: italics), else it is the
    link's own (`x.com/t_`: a link token's last character)."""
    opened = _opened(token[: len(token) - len(token.lstrip(_TRAILING))])
    end = len(token)
    while end and token[end - 1] in _TRAILING:
        char = token[end - 1]
        if char in opened:
            if opened[char] <= 0:
                break
            opened[char] -= 1
        end -= 1
    return token[:end]


def _authority_of(url: str) -> str:
    return url.split("/", 3)[2]


def _run_urls(run: str, schemed_only: bool, keep_signatures: bool) -> list[str]:
    """The URLs in one run of text without whitespace or "<": its autolinks,
    then bare links (unless `schemed_only`) and links markdown may cut short
    when they name another host. A bare link is read whole, "_" included; the
    pieces emphasis cuts it into are kept only when they name another host."""
    urls = [
        u
        for scheme, rest in _autolinks(run)
        if (u := _normalise(scheme, rest, bare=False, keep_signature=keep_signatures))
    ]
    authorities = {_authority_of(u) for u in urls}
    first = _SCHEME.search(run)
    if first is not None and not MARKDOWN_OPENER.search(run, 0, first.start()):
        # nothing before the first link opens markdown that could close inside
        # it: Discord links the rest of the run, and the pieces after its scheme
        # are part of it (web.archive.org/web/*/https://x.com/*), not links
        run = run[: first.start()]
    for token in _BARE_TOKEN.findall(run):
        token = _bare_end(token)
        whole = None
        if not schemed_only and not _SCHEME.search(token):
            whole = _bare_url(token, keep_signatures)
        if whole:
            urls.append(whole)
        hosts = {_authority_of(whole)} if whole else set()
        for scheme, rest in _cut_links(token):
            if scheme is None:
                if schemed_only:
                    continue
                if (url := _bare_url(rest, keep_signatures)) and _authority_of(url) in hosts:
                    continue  # a piece of the whole bare link
            elif (
                url := _normalise(scheme, rest, bare=False, keep_signature=keep_signatures)
            ) and _authority_of(url) in authorities:
                continue
            if url:
                urls.append(url)
    return urls


def extract_urls(
    text: str,
    limit: int | None = None,
    *,
    schemed_only: bool = False,
    keep_signatures: bool = False,
) -> list[str]:
    """Every URL in `text`, deobfuscated and normalised (see module docstring),
    at most `limit` (None: up to MAX_URLS). `schemed_only`: only those written
    with their scheme, not bare "evil.com/x" or "www.evil.com".
    `keep_signatures`: Discord CDN links keep their signature."""
    cap = MAX_URLS if limit is None else min(limit, MAX_URLS)
    return _urls(text, cap, schemed_only, keep_signatures)


@lru_cache(maxsize=64)
def too_many_urls(text: str) -> bool:
    """Whether `text` holds more than MAX_URLS different links: `extract_urls`
    stops there, so a link after them would go unchecked (a decoy flood).
    Cached per text: every message is asked."""
    return len(_urls(text, MAX_URLS + 1, False, False)) > MAX_URLS


def _urls(text: str, cap: int, schemed_only: bool, keep_signatures: bool) -> list[str]:
    """`extract_urls` reading at most `cap` links."""
    urls: dict[str, None] = {}
    for reading in space_readings(text):
        readable = _HXXP.sub(r"http\1", _drop_invisible(reading).replace("\\", "/"))
        for run in _LINK_RUN.findall(readable):
            for url in _run_urls(run, schemed_only, keep_signatures):
                if len(urls) >= cap:
                    return list(urls)
                urls[url] = None
    return list(urls)


def signed_cdn_urls(text: str) -> dict[str, str]:
    """The signed Discord CDN links in `text`: each as `extract_urls` writes
    it (unsigned) -> as posted (`keep_signatures`); the last one for a file."""
    signed: dict[str, str] = {}
    for url in extract_urls(text, keep_signatures=True):
        if _authority_of(url) not in DISCORD_CDN_HOSTS:
            continue
        if (unsigned := renormalise_url(url)) is not None and unsigned != url:
            signed[unsigned] = url
    return signed


def unquote_layers(text: str) -> str:
    """`text` percent-decoded until it no longer changes, at most MAX_DECODES
    times ("%252e" is "%2e" is ".")."""
    for _ in range(MAX_DECODES):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


def host_of(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.rstrip(".") if host else None


def is_discord_attachment(url: str) -> bool:
    """Whether `url` is a file on Discord's CDN, served only to its signed link."""
    return host_of(url) in DISCORD_CDN_HOSTS
