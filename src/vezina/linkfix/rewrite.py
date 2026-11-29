"""Pure link rewriting: embed-proxy hosts and tracking-parameter removal.

Nothing here touches Discord; cogs/links.py applies it to messages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# --- Embed proxies -----------------------------------------------------------
# host (without www./m./mobile.) -> (proxy host, path regex that must match)
EMBED_PROXIES: dict[str, tuple[str, re.Pattern[str]]] = {
    # fxtwitter shows the tweet author's avatar even on video tweets; vxtwitter doesn't.
    "x.com": ("fxtwitter.com", re.compile(r"^/[^/]+/status/\d+")),
    "twitter.com": ("fxtwitter.com", re.compile(r"^/[^/]+/status/\d+")),
    "instagram.com": ("kkinstagram.com", re.compile(r"^/(?:[^/]+/)?(?:p|reels?|tv|share)/")),
    "tiktok.com": ("tnktok.com", re.compile(r"^/(?:@[^/]+/(?:video|photo)/\d+|t/\w+)")),
    "vm.tiktok.com": ("vm.tnktok.com", re.compile(r"^/\w+")),
    "bsky.app": ("bskx.app", re.compile(r"^/profile/[^/]+/post/\w+")),
}

# --- Tracking parameters -----------------------------------------------------
# Removed from every URL.
GLOBAL_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "gclsrc",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "twclid",
        "ttclid",
        "li_fat_id",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmi",
        "mkt_tok",
        "igshid",
        "igsh",
        "oly_anon_id",
        "oly_enc_id",
        "vero_id",
        "rb_clickid",
        "s_cid",
        "ncid",
        "srsltid",
    }
)
GLOBAL_PREFIXES = ("utm_", "pk_", "mtm_", "hsa_")

# host suffix -> params to remove ("*" = drop the whole query string).
SITE_PARAMS: dict[str, frozenset[str]] = {
    "youtube.com": frozenset(
        {"si", "feature", "pp", "ab_channel", "embeds_referring_euri", "source_ve_path"}
    ),
    "youtu.be": frozenset({"si", "feature", "pp"}),
    "spotify.com": frozenset(
        {"si", "context", "nd", "dl_branch", "_branch_match_id", "_branch_referrer"}
    ),
    "spotify.link": frozenset({"*"}),
    "x.com": frozenset({"*"}),
    "twitter.com": frozenset({"*"}),
    "instagram.com": frozenset({"*"}),
    "tiktok.com": frozenset({"*"}),
    "threads.net": frozenset({"xmt", "slof"}),
    "threads.com": frozenset({"xmt", "slof"}),
    "facebook.com": frozenset({"mibextid", "rdid", "sfnsn", "ref", "__tn__", "__cft__[0]"}),
    "reddit.com": frozenset(
        {
            "share_id",
            "rdt",
            "ref",
            "ref_source",
            "context",
            "$deep_link",
            "$3p",
            "_branch_match_id",
            "correlation_id",
            "post_fullname",
            "post_index",
        }
    ),
    "soundcloud.com": frozenset({"si", "ref", "p", "c"}),
    "music.apple.com": frozenset({"ls", "itscg", "itsct", "at", "ct", "app", "uo"}),
    "twitch.tv": frozenset({"tt_content", "tt_medium", "sr"}),
    "linkedin.com": frozenset(
        {
            "trk",
            "trkInfo",
            "trackingId",
            "lipi",
            "midToken",
            "midSig",
            "eid",
            "originalSubdomain",
            "rcm",
        }
    ),
    "amazon.com": frozenset({"*"}),
    "amazon.co.uk": frozenset({"*"}),
    "amazon.ca": frozenset({"*"}),
    "amazon.de": frozenset({"*"}),
    "ebay.com": frozenset(
        {
            "_trkparms",
            "_trksid",
            "mkevt",
            "mkcid",
            "mkrid",
            "campid",
            "toolid",
            "customid",
            "hash",
            "amdata",
            "itmmeta",
        }
    ),
    "etsy.com": frozenset(
        {
            "click_key",
            "click_sum",
            "ref",
            "pro",
            "sts",
            "frs",
            "ga_order",
            "ga_search_type",
            "ga_view_type",
            "ga_search_query",
            "pf_from",
            "sr_prefetch",
            "plkey",
            "organic_search_click",
            "ls",
        }
    ),
    "aliexpress.com": frozenset({"*"}),
    "medium.com": frozenset({"source", "sk"}),
    "google.com": frozenset(
        {
            "ved",
            "ei",
            "sxsrf",
            "gs_lcp",
            "gs_lp",
            "sclient",
            "oq",
            "aqs",
            "sourceid",
            "uact",
            "iflsig",
            "bih",
            "biw",
            "dpr",
            "sca_esv",
            "sca_upv",
        }
    ),
    "imdb.com": frozenset(
        {"ref_", "pf_rd_m", "pf_rd_p", "pf_rd_r", "pf_rd_s", "pf_rd_t", "pf_rd_i"}
    ),
    "pinterest.com": frozenset({"invite_code", "sender", "sfo"}),
    "steampowered.com": frozenset({"snr"}),
    "steamcommunity.com": frozenset({"snr"}),
}

_URL_RE = re.compile(r"https?://[^\s<>|\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}*_~"
_SKIP_RE = re.compile(r"```.*?```|`[^`\n]*`|<https?://[^>\s]+>", re.DOTALL)
_SPOILER_RE = re.compile(r"\|\|.+?\|\|", re.DOTALL)


def _base_host(host: str) -> str:
    host = host.lower().rstrip(".")
    for p in ("www.", "mobile.", "m."):
        if host.startswith(p):
            return host[len(p) :]
    return host


def _site_rule(host: str) -> frozenset[str]:
    for suffix, params in SITE_PARAMS.items():
        if (
            host == suffix
            or host.endswith("." + suffix)
            or (
                # amazon/ebay/etc. regional variants share the rule: amazon.com.au etc.
                suffix.startswith("amazon.") and host.startswith("amazon.")
            )
        ):
            return params
    return frozenset()


def _is_tracking(key: str, site: frozenset[str]) -> bool:
    k = key.lower()
    return k in GLOBAL_PARAMS or k.startswith(GLOBAL_PREFIXES) or key in site or k in site


def clean_url(url: str, overrides: dict[str, str] | None = None) -> str:
    """Remove tracking params and apply embed proxies. Returns url unchanged if nothing applies.

    overrides maps a source host (e.g. "x.com") to a different proxy host.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.hostname:
        return url
    host = _base_host(parts.hostname)
    path, query = parts.path, parts.query
    site = _site_rule(host)

    if "*" in site:
        query = ""
    elif query:
        pairs = parse_qsl(query, keep_blank_values=True)
        kept = [(k, v) for k, v in pairs if not _is_tracking(k, site)]
        if len(kept) != len(pairs):
            query = urlencode(kept, doseq=True)

    if host.startswith("amazon."):
        # /Some-Title/dp/B00X/ref=sr_1_1 -> /dp/B00X
        m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", path)
        if m:
            path = f"/dp/{m.group(1)}"

    netloc = parts.netloc
    proxy = EMBED_PROXIES.get(host)
    if proxy and proxy[1].match(path):
        netloc = (overrides or {}).get(host, proxy[0])

    if (netloc, path, query) == (parts.netloc, parts.path, parts.query):
        return url
    return urlunsplit((parts.scheme, netloc, path, query, parts.fragment))


@dataclass(frozen=True)
class FoundLink:
    original: str
    fixed: str
    spoiler: bool

    @property
    def proxied(self) -> bool:
        return _base_host(urlsplit(self.original).hostname or "") != _base_host(
            urlsplit(self.fixed).hostname or ""
        )


def _strip_trailing(url: str) -> str:
    # Trim punctuation that is probably sentence text, but keep balanced parens (wikipedia).
    while url and url[-1] in _TRAILING:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def find_links(content: str, overrides: dict[str, str] | None = None) -> list[FoundLink]:
    """Find URLs in a message that would change after cleaning.

    URLs inside code or <angle brackets> (user suppressed the embed) are ignored.
    """
    skip = [m.span() for m in _SKIP_RE.finditer(content)]
    spoilers = [m.span() for m in _SPOILER_RE.finditer(content)]
    out: list[FoundLink] = []
    seen: set[str] = set()
    for m in _URL_RE.finditer(content):
        start = m.start()
        if any(a <= start < b for a, b in skip):
            continue
        raw = _strip_trailing(m.group(0))
        if raw in seen:
            continue
        seen.add(raw)
        fixed = clean_url(raw, overrides)
        if fixed != raw:
            out.append(FoundLink(raw, fixed, any(a <= start < b for a, b in spoilers)))
    return out


def rewrite_content(content: str, links: list[FoundLink]) -> str:
    """Replace each original URL with its fixed version in the message text."""
    for link in sorted(links, key=lambda found: len(found.original), reverse=True):
        content = content.replace(link.original, link.fixed)
    return content


def twitter_overrides(proxy: str) -> dict[str, str]:
    """`overrides` sending X/Twitter links to `proxy` (one of TWITTER_PROXIES)."""
    return {"x.com": proxy, "twitter.com": proxy}


def reply_text(links: list[FoundLink], limit: int = 2000) -> str:
    """The fixed links one per line (spoilered ones stay spoilered), as many as fit."""
    lines: list[str] = []
    for link in links:
        line = f"||{link.fixed}||" if link.spoiler else link.fixed
        if len("\n".join([*lines, line])) > limit:
            break
        lines.append(line)
    return "\n".join(lines)
