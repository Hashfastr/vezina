"""VirusTotal link checks (API v3): links members post are looked up and the
poster is quarantined when enough engines flag one.

One URL, in steps (`VirusTotalClient`):
  lookup  GET /urls/{id} (id: the URL base64url-encoded, no padding)
  submit  POST /urls, when VirusTotal doesn't know the URL or its analysis is
          old: a clean one past `[virustotal] rescan_clean_after_hours` (a
          site turns malicious after it was first scanned), a flagging one
          past `rescan_flagged_after_days` (0, the default: never, a flagging
          result is acted on however old)
  poll    GET /analyses/{id}, after each of POLL_DELAYS until "completed"
          (the older analysis is the fallback when clean: an old flagging
          one that was resubmitted is no verdict, never acted on)
The score is how many engines flag the link (malicious + suspicious), the
"10" of VirusTotal's "10/94"; `[virustotal] threshold = 10` acts at 10 or
more. `min_malicious` (0 = off) also asks for that many engines saying
"malicious".

Every request spends one slot of `RequestBudget`: a per-minute token bucket and
a count per UTC day and per UTC calendar month (VirusTotal's own quotas; the
free tier is 4/min, 500/day, 15.5K/month), the counts kept in the database so
a restart doesn't reset them. A 429 pauses every request (doubling up to
MAX_BACKOFF_SECONDS); a spent day (month) stops lookups until the next UTC day
(month), logged, and `on_spent` tells #mod-log once. Rescans of old clean
results stop RESCAN_RESERVE requests before the day's (month's) end, kept for
links VirusTotal doesn't know. A failed request is "no verdict": nothing raises.
VirusTotal refusing the API key (401, 403) is logged and `on_refused` told, once
until it answers otherwise again (a key revoked while running too).

`LinkScanner` keeps all this off on_message: `submit` only schedules, and a
message stays up while its links wait. Each link's nested links are checked
too (`nested_urls`: an open redirect's destination in its query or path,
`google.com/url?q=https://evil.com`; a known redirect's without a scheme too,
`google.com/url?q=evil.com/x`, `google.com/amp/s/evil.com/x`). It skips
SKIP_DOMAINS (and subdomains), SKIP_HOSTS (exactly), GitHub's pages but not
the files uploaded there, Discord CDN files but programs, archives, documents
and web pages (`is_skipped`), and links a ban covers
(vezina.moderation.linkbans: known bad, acted on without VirusTotal),
answers every link of a message from the `link_scans` cache (a
clean result for `clean_cache_days`, a malicious one for good), and dedupes
links being checked: every message posting the same link waits on one lookup,
and `on_flagged` gets them all. `member_lookups_per_hour` counts the VirusTotal
requests a member's links cost in a rolling hour: a link the cache can't
answer needs one free (its lookup), and its submit and polls are counted too
(even past the limit: an analysis under way isn't stopped), as is a deferred
check's retry; `member_requests_per_day` caps them in a rolling day the same
way. When a message has more such links than the member may spend,
the most telling go first, so decoys can't hide the real
link: hosts never checked before, one link per host, the message's first and
last links. Only the most telling MESSAGE_LINKS_MAX of a message are looked up
at all: the rest are given up and `on_over_budget` reports them (that order is
the poster's to game, so the cog removes such a message); one of them another
message posted meanwhile (joining its check) is still checked, as that
message's own. `drop_member` forgets a quarantined or banned member's deferred
checks and queued links, returning their posts (for the caller to delete).
`unchecked` tells which messages still have a link waiting for its verdict
(/skrum leaves those behind). One worker sends
the requests; an analysis waits for its next poll in a schedule, not in the
worker. At most QUEUE_MAX links wait in memory.

No link is dropped: a check that can't run now is deferred to the database
(`link_checks_pending`, one row per URL with every message that posted it,
`PostedLink`, in `link_check_posts`), so a restart doesn't lose it either. It
is deferred when the queue is full (the poster's own oldest link spills, else
one of the member with the most waiting), the member is over their hourly or
daily requests (until one frees up; `on_over_budget` once an hour), the quota
is spent (until it resets), VirusTotal paused us (429, until the pause ends),
or a check ends without a verdict (retried after RETRY_FIRST, doubling up to
RETRY_MAX). A member has at most MEMBER_DEFERRED_MAX deferred checks: past
that their oldest is given up for the new one (logged, and `on_over_budget`
reports every message that pushes one out: a flood of links; one pushed out by
a retry or a full queue goes to `on_given_up`). The worker
retries due checks, those that failed least first, then oldest first, when
the in-memory queue is empty; while the quota is spent or paused,
or the retried check's member is over their requests, every due check (of
that member) is put off in one go (when the database can't be written, the
worker waits MIN_BACKOFF_SECONDS rather than pick the same check again). A
check that has to be deferred again over DEFERRED_MAX_AGE after its first
deferral is given up (logged, and its posts, left up unchecked, handed to
`on_given_up`: one call per batch given up). A verdict on
a URL covers its deferred posts:
`on_flagged` gets them beside the messages still in memory. Every log line
about a message's links names them (defanged, `shown_links`).

A Discord attachment link (`unmask.DISCORD_CDN_HOSTS`) is checked, cached,
deduped and banned unsigned (one file, one URL), but Discord serves the file
only to its signed link (`?ex=&is=&hm=`, live ~24 h): an unsigned or expired
one gets an error page, which VirusTotal would call clean. So `submit` takes
the signed links as posted (`unmask.signed_cdn_urls`); the latest one for a
file is kept beside its check (in `link_checks_pending.signed_url` when
deferred) and is what VirusTotal is asked about, the lookup too (its id is the
signed URL's: an analysis of the unsigned one is of the error page, and a
repost's new signature is a miss, submitted anew). One nested in a posted
link (a redirect's destination) keeps the signature it carries there
(`nested_signed_cdn_urls`). A file without a live signed link (expired, or
nested without one) is given up, logged, without a request; an expired one's
posts go to `on_given_up` too (an uploaded file still shows in its message,
re-signed). A clean result
for one is never cached (VirusTotal may not have got the file): a repost is
checked again; a flagging one is.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import heapq
import itertools
import json
import logging
import re
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from vezina.config import TWITTER_PROXIES, VirusTotalConfig
from vezina.db import Database
from vezina.linkfix.rewrite import EMBED_PROXIES
from vezina.moderation.detectors import domain_matches
from vezina.moderation.filetypes import (
    ARCHIVE_EXTENSIONS,
    EXECUTABLE_EXTENSIONS,
    OLE_DOCUMENT_EXTENSIONS,
    ZIP_DOCUMENT_EXTENSIONS,
    last_extension,
)
from vezina.moderation.unmask import (
    DISCORD_CDN_HOSTS,
    DISCORD_SIGNATURE_PARAMS,
    MAX_DECODES,
    extract_urls,
    renormalise_url,
)
from vezina.services.defang import defang_url

if TYPE_CHECKING:
    from vezina.moderation.linkbans import LinkBans  # it imports this module

log = logging.getLogger(__name__)

API = "https://www.virustotal.com/api/v3"
REQUEST_SECONDS = 20.0
RESCAN_RESERVE = 50  # requests a day kept for unknown links: no rescans past this
POLL_DELAYS = (15.0, 30.0, 60.0, 60.0)  # seconds before each poll of a new analysis
MIN_BACKOFF_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 3600.0
QUEUE_MAX = 200  # links waiting for VirusTotal in memory (more are deferred)
MEMBER_WINDOW_SECONDS = 3600.0  # member_lookups_per_hour's hour
MEMBER_DAY_SECONDS = 86400.0  # member_requests_per_day's day (a rolling one)
QUOTA_KV_KEY = "virustotal_quota"  # kv: the day's and month's request counts
RETRY_FIRST = timedelta(minutes=5)  # a check without a verdict is retried after this...
RETRY_MAX = timedelta(hours=6)  # ...doubling up to this
# a spent quota's reset is waited for at least this long (in case the budget's
# day and the scanner's clock disagree: never a busy loop)
QUOTA_WAIT_MIN = timedelta(minutes=1)
DEFERRED_MAX_AGE = timedelta(days=7)  # a check deferred this long is given up
MEMBER_DEFERRED_MAX = 100  # deferred checks one member may have; past it their oldest goes
MESSAGE_LINKS_MAX = 20  # links of one message looked up (most telling first); more are given up
LINKS_SHOWN = 5  # links named in one log line, then "+N more"
NESTED_MAX = 5  # nested links read out of one link
NESTED_DEPTH = 3  # a redirect to a redirect to ...: unwrapped this many layers

# NHL clubs' own domains. Team sites live under nhl.com/<team>; these are the
# clubs' vanity domains, each checked to redirect there (Dec 2026). Only
# verified ones: a listed domain that lapsed could be bought by anyone.
NHL_TEAM_DOMAINS = (
    "anaheimducks.com",
    "arizonacoyotes.com",
    "bostonbruins.com",
    "sabres.com",
    "buffalosabres.com",
    "calgaryflames.com",
    "carolinahurricanes.com",
    "chicagoblackhawks.com",
    "blackhawks.com",
    "coloradoavalanche.com",
    "bluejackets.com",
    "dallasstars.com",
    "detroitredwings.com",
    "edmontonoilers.com",
    "floridapanthers.com",
    "lakings.com",
    "wild.com",
    "canadiens.com",
    "nashvillepredators.com",
    "newjerseydevils.com",
    "newyorkislanders.com",
    "newyorkrangers.com",
    "nyrangers.com",
    "ottawasenators.com",
    "senators.com",
    "philadelphiaflyers.com",
    "pittsburghpenguins.com",
    "sanjosesharks.com",
    "sjsharks.com",
    "seattlekraken.com",
    "stlouisblues.com",
    "stlblues.com",
    "tampabaylightning.com",
    "mapleleafs.com",
    "torontomapleleafs.com",
    "utahhockeyclub.com",
    "utahmammoth.com",
    "canucks.com",
    "vancouvercanucks.com",
    "vegasgoldenknights.com",
    "washingtoncapitals.com",
    "winnipegjets.com",
)

# Embed fixers members post themselves (they re-serve a post from the site
# it's on so Discord previews it), beyond the link fixer's own proxies. Checked
# to point at the fixer projects (Dec 2026); the joke ones are vxtwitter's and
# FxEmbed's aliases. Not instagramez.com (redirects to an ad network) or the
# parked fxreddit.com / dead ddinstagram.com.
EMBED_FIXER_DOMAINS = (
    "fxtwitter.com",
    "fixupx.com",
    "twittpr.com",
    "girlcockx.com",
    "vxtwitter.com",
    "fixvx.com",
    "stupidpenisx.com",
    "furryfeetx.com",
    "kkinstagram.com",
    "vxinstagram.com",
    "uuinstagram.com",
    "tnktok.com",
    "vxtiktok.com",
    "tiktxk.com",
    "bskx.app",
    "fxbsky.app",
    "bskye.app",
    "vxreddit.com",
    "rxddit.com",
)

# Sites members link all day that are safe to skip (their subdomains too), and
# the link fixer's hosts (originals and its embed proxies).
SKIP_DOMAINS = frozenset(
    {
        # Discord (not its CDN: DISCORD_CDN_DOMAINS), GIFs, social media
        "discord.com",
        "discord.gg",
        "tenor.com",
        "giphy.com",
        "gfycat.com",
        "imgur.com",
        "streamable.com",
        "youtube.com",
        "youtu.be",
        "twitch.tv",
        "twitter.com",
        "x.com",
        "bsky.app",
        "reddit.com",
        "redd.it",
        "instagram.com",
        "tiktok.com",
        "facebook.com",
        "fb.com",
        "fb.watch",
        "threads.net",
        "threads.com",
        "bsky.social",
        "mastodon.social",
        "linkedin.com",
        "pinterest.com",
        "snapchat.com",
        # (no link shorteners such as t.co or bit.ly: they lead anywhere)
        # hockey, first party: leagues and governing bodies
        "nhl.com",
        "nhle.com",
        "nhl.tv",
        "nhlpa.com",
        "thepwhl.com",
        "theahl.com",
        "echl.com",
        "chl.ca",
        "ontariohockeyleague.com",
        "whl.ca",
        "theqmjhl.ca",
        "lhjmq.qc.ca",
        "iihf.com",
        "hockeycanada.ca",
        "usahockey.com",
        "hhof.com",
        *NHL_TEAM_DOMAINS,
        # hockey media
        "sportsnet.ca",
        "tsn.ca",
        "espn.com",
        "theathletic.com",
        "thescore.com",
        "dailyfaceoff.com",
        "puckpedia.com",
        "capwages.com",
        "hockey-reference.com",
        "naturalstattrick.com",
        "moneypuck.com",
        "eliteprospects.com",
        "foxsports.com",
        "nbcsports.com",
        "si.com",
        "bleacherreport.com",
        # news and everyday sites
        "nytimes.com",
        "cbc.ca",
        "apnews.com",
        "reuters.com",
        "bbc.co.uk",
        "theguardian.com",
        "cnn.com",
        "usatoday.com",
        "yahoo.com",
        "wikipedia.org",
        "apple.com",
        "spotify.com",
        "imdb.com",
        *EMBED_FIXER_DOMAINS,
        *TWITTER_PROXIES,
        *EMBED_PROXIES,
        *(proxy for proxy, _ in EMBED_PROXIES.values()),
    }
)

# Hosts skipped exactly, not their subdomains: Google's, Tumblr's and
# Discord's old domain's own pages. Google's subdomains such as docs, sites,
# drive and forms serve anyone's pages and files, and every Tumblr blog
# (`<name>.tumblr.com`) is its owner's HTML, so they are looked up; so are
# Google's redirects' destinations (`google.com/url?q=...`, see `nested_urls`).
SKIP_HOSTS = frozenset(
    {
        "google.com",
        "www.google.com",
        "news.google.com",
        "maps.google.com",
        "tumblr.com",
        "www.tumblr.com",
        "discordapp.com",
        "www.discordapp.com",
    }
)

# Discord's CDN (cdn.discordapp.com, media.discordapp.net, images-ext-1...)
# serves anyone's uploads: a file there is looked up when its name is a
# program, archive, document, web page or has no extension (RISKY_FILE_EXTENSIONS);
# images and videos, nearly all of them, are skipped (each upload is a new URL:
# looking them all up would spend the quota).
DISCORD_CDN_DOMAINS = frozenset({"discordapp.com", "discordapp.net"})
RISKY_FILE_EXTENSIONS = (
    EXECUTABLE_EXTENSIONS
    | ARCHIVE_EXTENSIONS
    | ZIP_DOCUMENT_EXTENSIONS
    | OLE_DOCUMENT_EXTENSIONS
    | frozenset(
        {".pdf", ".rtf", ".html", ".htm", ".xhtml", ".shtml", ".mht", ".mhtml", ".svg", ".svgz"}
    )
)

# GitHub's own pages and its repositories' (code, issues) are skipped; files
# anyone uploads there are looked up: release downloads, raw files and source
# archives (`/<owner>/<repo>/releases/download/...`, the latest release's
# `/releases/latest/download/...`, `/raw/`, `/archive/`, a `?raw=` blob), issue
# and comment attachments (`/<owner>/<repo>/files/...`, `/user-attachments/...`).
# Its subdomains (gist, codeload, ...) and githubusercontent.com are looked up too.
GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_FILE_PATH = re.compile(
    r"/(?:user-attachments/|[^/]+/[^/]+/(?:releases/(?:latest/)?download|raw|archive|files)/)",
    re.IGNORECASE,
)

# Query parameters naming an open redirect's destination, read even when it is
# written without a scheme (`?u=evil.com/login`); `q` only on a redirect page
# (`google.com/url?q=`, `youtube.com/redirect?q=`): elsewhere it is a search.
REDIRECT_PARAMS = frozenset({"url", "u"})
REDIRECT_PAGE_PARAMS = frozenset({"q"})
REDIRECT_PAGES = frozenset({"/url", "/redirect"})
AMP_PREFIX = "/amp/s/"  # google.com/amp/s/<host>/<path>: Google's copy of https://<host>/<path>


@dataclass(frozen=True)
class Score:
    """Engine counts of one analysis."""

    malicious: int = 0
    suspicious: int = 0
    harmless: int = 0
    undetected: int = 0

    @classmethod
    def from_stats(cls, stats: Mapping[str, Any]) -> Score:
        def count(key: str) -> int:
            value = stats.get(key, 0)
            ok = isinstance(value, int) and not isinstance(value, bool) and value > 0
            return value if ok else 0

        return cls(count("malicious"), count("suspicious"), count("harmless"), count("undetected"))

    @property
    def flagged(self) -> int:
        return self.malicious + self.suspicious

    @property
    def engines(self) -> int:
        """Engines with a verdict (timeouts and unsupported ones excluded)."""
        return self.flagged + self.harmless + self.undetected

    def is_malicious(self, threshold: int, min_malicious: int = 0) -> bool:
        """At least `threshold` engines flag it (malicious + suspicious) and
        `min_malicious` of them say "malicious"."""
        return self.flagged >= threshold and self.malicious >= min_malicious

    def __str__(self) -> str:
        return f"{self.flagged}/{self.engines}"


@dataclass(frozen=True)
class UrlReport:
    """VirusTotal's last analysis of a URL; `score` None when it has none."""

    score: Score | None
    analysed: datetime | None = None


type AnalysisState = Literal["pending", "failed"]


def url_id(url: str) -> str:
    """VirusTotal's identifier of a URL: base64url without padding."""
    return base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def host_of(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.rstrip(".") if host else None


def is_discord_attachment(url: str) -> bool:
    """Whether `url` is a file on Discord's CDN, served only to its signed link."""
    return host_of(url) in DISCORD_CDN_HOSTS


def signature_expired(signed_url: str, now: datetime) -> bool:
    """Whether a signed Discord CDN link's signature has expired: its `ex`
    (expiry, hex Unix seconds) is past; False when it doesn't say."""
    try:
        query = urlsplit(signed_url).query
    except ValueError:
        return False
    expiry = dict(parse_qsl(query)).get("ex", "")
    try:
        return datetime.fromtimestamp(int(expiry, 16), UTC) <= now
    except (ValueError, OverflowError, OSError):
        return False


def is_skipped(url: str, extra: Iterable[str] = ()) -> bool:
    """Whether `url` is on a skipped site (or has no host to look up): a
    configured `extra` domain, SKIP_HOSTS, SKIP_DOMAINS, a GitHub page that
    isn't a file (GITHUB_HOSTS) or a Discord CDN file that isn't risky
    (DISCORD_CDN_DOMAINS)."""
    host = host_of(url)
    if not host:
        return True
    if host in SKIP_HOSTS or domain_matches(host, frozenset(extra)) is not None:
        return True
    if host in GITHUB_HOSTS:
        return not _github_file(url)
    if domain_matches(host, DISCORD_CDN_DOMAINS) is not None:
        return not risky_file(url)
    return domain_matches(host, SKIP_DOMAINS) is not None


def _github_file(url: str) -> bool:
    """Whether a github.com `url` serves a file anyone uploaded (GITHUB_HOSTS)."""
    parts = urlsplit(url)
    raw = any(name == "raw" for name, _ in parse_qsl(parts.query, keep_blank_values=True))
    return raw or _GITHUB_FILE_PATH.match(parts.path) is not None


def risky_file(url: str) -> bool:
    """Whether `url`'s file name (its last path segment) has a risky extension
    (RISKY_FILE_EXTENSIONS) or none; False for no file name. A Discord file
    (posted as a link or uploaded) is looked up only then."""
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    for _ in range(MAX_DECODES):  # "x%252eexe" is x.exe encoded twice
        name = unquote(name)
    if not name:
        return False
    extension = last_extension(name)
    return not extension or extension in RISKY_FILE_EXTENSIONS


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


def shown_links(urls: Iterable[str], limit: int = LINKS_SHOWN) -> str:
    """`urls` for a log line: defanged, comma-separated, the first `limit`
    then "+N more"."""
    urls = list(urls)
    shown = [defang_url(url) for url in urls[:limit]]
    if len(urls) > limit:
        shown.append(f"+{len(urls) - limit} more")
    return ", ".join(shown)


def analysed_on(analysed: datetime | None) -> str:
    """When VirusTotal's result was had, for a log line."""
    return "unknown date" if analysed is None else analysed.isoformat(timespec="minutes")


@dataclass(frozen=True)
class PostedLink:
    """A message that posted a link whose check was deferred: enough to find it
    again (after a restart too) and act on its poster. `staff`: posted by a
    moderator, administrator or the owner."""

    guild_id: int
    channel_id: int
    message_id: int
    author_id: int
    posted_at: datetime
    staff: bool = False

    def __str__(self) -> str:
        return f"message {self.message_id} in channel {self.channel_id} by {self.author_id}"


@dataclass(frozen=True)
class UncheckedLinks:
    """A message's links VirusTotal won't check now, for `on_over_budget`.
    `deferred`: over its member's requests, checked later.
    `given_up`: never checked, over MESSAGE_LINKS_MAX in the message.
    `evicted`: the member's oldest deferred checks, given up to make room for
    these (they had MEMBER_DEFERRED_MAX: a flood of links)."""

    deferred: tuple[str, ...] = ()
    given_up: tuple[str, ...] = ()
    evicted: tuple[str, ...] = ()


type QuotaPeriod = Literal["daily", "monthly"]


@dataclass(frozen=True)
class SpentQuota:
    """A spent VirusTotal quota: no lookups until `resets` (00:00 UTC that day)."""

    period: QuotaPeriod
    limit: int
    resets: date


def _next_month(day: date) -> date:
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


class RequestBudget:
    """VirusTotal's quotas, kept on our side: `per_minute` requests as a token
    bucket, `per_day` per UTC day, `per_month` per UTC calendar month, and a
    pause after a 429. `on_spent` runs once when a day's or month's quota is
    spent. With a `db`, the day's and month's counts are kept in its kv store
    (QUOTA_KV_KEY, loaded on the first `take`, written after each request), so
    a restart doesn't hand out a spent quota again; the minute's bucket isn't."""

    def __init__(
        self,
        per_minute: int,
        per_day: int,
        per_month: int = 15_500,
        *,
        db: Database | None = None,
        on_spent: Callable[[SpentQuota], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.per_minute, self.per_day, self.per_month = per_minute, per_day, per_month
        self._db = db
        self._loaded = db is None
        self._on_spent = on_spent
        self._clock, self._today, self._sleep = clock, today, sleep
        self._tokens = float(per_minute)
        self._refilled = clock()
        self._day = today()
        self._month = self._day.strftime("%Y-%m")
        self._used_day = 0
        self._used_month = 0
        self._paused_until = 0.0
        self._backoff = 0.0
        self._lock = asyncio.Lock()  # waiters take their turn in order

    def _refill(self, now: float) -> None:
        rate = self.per_minute / 60
        self._tokens = min(float(self.per_minute), self._tokens + (now - self._refilled) * rate)
        self._refilled = now

    def _roll(self) -> None:
        """Start a new day's (and month's) count when it has begun (UTC)."""
        if (day := self._today()) != self._day:
            self._day, self._used_day = day, 0
        if (month := day.strftime("%Y-%m")) != self._month:
            self._month, self._used_month = month, 0

    def left_today(self) -> int:
        """Requests left today (UTC): the day's quota, or less of the month's."""
        self._roll()
        return min(self.per_day - self._used_day, self.per_month - self._used_month)

    def spent_until(self) -> datetime | None:
        """When requests come back (00:00 UTC of the next day, or month) while
        today's or this month's quota is spent; None while some are left."""
        self._roll()
        if self._used_month >= self.per_month:
            resets = _next_month(self._day)
        elif self._used_day >= self.per_day:
            resets = self._day + timedelta(days=1)
        else:
            return None
        return datetime(resets.year, resets.month, resets.day, tzinfo=UTC)

    def paused_for(self) -> float:
        """Seconds left of the pause after a 429 (0: not paused)."""
        return max(0.0, self._paused_until - self._clock())

    async def _load(self) -> None:
        """The counts a previous run stored, for the current day and month."""
        self._loaded = True
        assert self._db is not None
        try:
            stored = json.loads(await self._db.kv_get(QUOTA_KV_KEY) or "{}")
            self._roll()
            if stored.get("day") == self._day.isoformat():
                self._used_day = max(self._used_day, int(stored["day_used"]))
            if stored.get("month") == self._month:
                self._used_month = max(self._used_month, int(stored["month_used"]))
        except Exception:
            log.exception("loading the VirusTotal quota counts failed")

    async def _store(self) -> None:
        assert self._db is not None
        counts = {
            "day": self._day.isoformat(),
            "day_used": self._used_day,
            "month": self._month,
            "month_used": self._used_month,
        }
        try:
            await self._db.kv_set(QUOTA_KV_KEY, json.dumps(counts))
        except Exception:
            log.exception("storing the VirusTotal quota counts failed")

    async def take(self) -> bool:
        """Wait for a request slot; False (without waiting) when today's or this
        month's quota is spent."""
        async with self._lock:
            if not self._loaded:
                await self._load()
            if self.left_today() <= 0:
                return False
            while True:
                now = self._clock()
                if now < self._paused_until:
                    await self._sleep(self._paused_until - now)
                    continue
                self._refill(now)
                if self._tokens >= 1:
                    self._tokens -= 1
                    self._roll()
                    self._used_day += 1
                    self._used_month += 1
                    if self._db is not None:
                        await self._store()
                    if self._used_month == self.per_month:
                        self._spent(SpentQuota("monthly", self.per_month, _next_month(self._day)))
                    elif self._used_day == self.per_day:
                        resets = self._day + timedelta(days=1)
                        self._spent(SpentQuota("daily", self.per_day, resets))
                    return True
                await self._sleep((1 - self._tokens) * 60 / self.per_minute)

    def _spent(self, spent: SpentQuota) -> None:
        log.warning(
            "VirusTotal %s quota (%d) spent until %s 00:00 UTC",
            spent.period,
            spent.limit,
            spent.resets.isoformat(),
        )
        if self._on_spent is not None:
            try:
                self._on_spent(spent)
            except Exception:
                log.exception("reporting the spent VirusTotal quota failed")

    def rate_limited(self) -> float:
        """VirusTotal said 429: pause every request; returns the pause (seconds)."""
        self._backoff = min(MAX_BACKOFF_SECONDS, max(MIN_BACKOFF_SECONDS, self._backoff * 2))
        self._paused_until = self._clock() + self._backoff
        self._tokens = 0.0
        return self._backoff

    def succeeded(self) -> None:
        self._backoff = 0.0


def _attributes(response: httpx.Response) -> dict[str, Any]:
    try:
        attributes = response.json()["data"]["attributes"]
    except (ValueError, KeyError, TypeError):
        return {}
    return attributes if isinstance(attributes, dict) else {}


class VirusTotalClient:
    """Owns an httpx client (created on first use, closed by `close`).
    `on_refused(status)` runs when VirusTotal refuses the API key (401, 403):
    once, until it answers otherwise again."""

    def __init__(
        self,
        api_key: str,
        budget: RequestBudget,
        http: httpx.AsyncClient | None = None,
        *,
        on_refused: Callable[[int], None] | None = None,
    ) -> None:
        self._api_key = api_key
        self.budget = budget
        self._http = http
        self._on_refused = on_refused
        self._refused = False  # the key was refused, told already

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=REQUEST_SECONDS)
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _call(
        self, what: str, method: str, path: str, **kwargs: Any
    ) -> httpx.Response | None:
        """One request within the budget; None when skipped, failed or refused
        (429). `what` names it in the log (never the key or headers)."""
        if not await self.budget.take():
            log.info("VirusTotal %s skipped: quota spent", what)
            return None
        headers = {"x-apikey": self._api_key, "accept": "application/json"}
        try:
            response = await self.http.request(method, API + path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            log.warning("VirusTotal %s failed: %r", what, exc)
            return None
        self._key_answer(response.status_code)
        if response.status_code == 429:
            pause = self.budget.rate_limited()
            log.warning("VirusTotal quota exceeded (429): pausing lookups for %.0f s", pause)
            return None
        self.budget.succeeded()
        return response

    def _key_answer(self, status: int) -> None:
        """Warn (and tell `on_refused`) when VirusTotal starts refusing the API
        key: every check is then "no verdict", retried and given up in the end."""
        if status not in (401, 403):
            self._refused = False
            return
        if self._refused:
            return
        self._refused = True
        log.warning(
            "VirusTotal refused the API key (HTTP %s): link checks fail until it is fixed",
            status,
        )
        if self._on_refused is not None:
            try:
                self._on_refused(status)
            except Exception:
                log.exception("reporting the refused VirusTotal API key failed")

    async def lookup(self, url: str) -> UrlReport | None:
        """VirusTotal's last analysis of `url` (UrlReport(None): it has none);
        None when the request failed or the quota is spent."""
        shown = defang_url(url)
        response = await self._call(f"lookup of {shown}", "GET", f"/urls/{url_id(url)}")
        if response is None:
            return None
        if response.status_code == 404:
            log.info("VirusTotal lookup of %s: unknown (404)", shown)
            return UrlReport(None)
        if response.status_code != 200:
            log.warning("VirusTotal lookup of %s: HTTP %s", shown, response.status_code)
            return None
        attributes = _attributes(response)
        score = Score.from_stats(attributes.get("last_analysis_stats") or {})
        analysed = attributes.get("last_analysis_date")
        when = datetime.fromtimestamp(analysed, UTC) if isinstance(analysed, int) else None
        log.info(
            "VirusTotal lookup of %s: known, %s engines flag it (analysed %s)",
            shown,
            score,
            when.isoformat() if when else "never",
        )
        return UrlReport(score if score.engines else None, when)

    async def submit(self, url: str) -> str | None:
        """Ask for a new analysis of `url`; its id, or None."""
        shown = defang_url(url)
        response = await self._call(f"submit of {shown}", "POST", "/urls", data={"url": url})
        if response is None:
            return None
        try:
            analysis_id = str(response.json()["data"]["id"])
        except (ValueError, KeyError, TypeError):
            log.warning(
                "VirusTotal submit of %s: HTTP %s, no analysis id", shown, response.status_code
            )
            return None
        log.info("VirusTotal submitted %s: analysis %s", shown, analysis_id)
        return analysis_id

    async def poll(self, analysis_id: str) -> Score | AnalysisState:
        """The analysis' score once completed; "pending" (not yet, or the request
        didn't go through) or "failed"."""
        what = f"poll of analysis {analysis_id}"
        response = await self._call(what, "GET", f"/analyses/{analysis_id}")
        if response is None:
            return "pending"
        if response.status_code != 200:
            log.warning("VirusTotal %s: HTTP %s", what, response.status_code)
            return "failed"
        attributes = _attributes(response)
        if attributes.get("status") == "completed":
            score = Score.from_stats(attributes.get("stats") or {})
            log.info("VirusTotal %s: completed, %s engines flag it", what, score)
            return score
        log.info("VirusTotal %s: %s", what, attributes.get("status") or "no status")
        return "pending"


async def cached_score(
    db: Database,
    url: str,
    *,
    threshold: int,
    clean_days: int,
    now: datetime,
    min_malicious: int = 0,
) -> Score | None:
    """The stored result for `url`: a malicious one always, a clean one while fresh."""
    row = await db.fetchone(
        "SELECT malicious, suspicious, harmless, undetected, checked_at FROM link_scans "
        "WHERE url = ?",
        (url,),
    )
    if row is None:
        return None
    score = Score(row["malicious"], row["suspicious"], row["harmless"], row["undetected"])
    fresh = datetime.fromisoformat(row["checked_at"]) > now - timedelta(days=clean_days)
    return score if fresh or score.is_malicious(threshold, min_malicious) else None


async def store_score(
    db: Database,
    url: str,
    score: Score,
    *,
    threshold: int,
    clean_days: int,
    now: datetime,
    min_malicious: int = 0,
) -> None:
    """Remember `score` for `url`, dropping clean results past `clean_days`."""
    await db.execute(
        "INSERT INTO link_scans (url, malicious, suspicious, harmless, undetected, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (url) DO UPDATE SET malicious = excluded.malicious, "
        "suspicious = excluded.suspicious, harmless = excluded.harmless, "
        "undetected = excluded.undetected, checked_at = excluded.checked_at",
        (url, score.malicious, score.suspicious, score.harmless, score.undetected, now.isoformat()),
    )
    # Score.is_malicious in SQL
    await db.execute(
        "DELETE FROM link_scans WHERE checked_at <= ? AND NOT ("
        "malicious + suspicious >= ? AND malicious >= ?)",
        ((now - timedelta(days=clean_days)).isoformat(), threshold, min_malicious),
    )


async def host_checked(db: Database, host: str) -> bool:
    """Whether some link on `host` was checked before (a result is stored)."""
    ranges: list[str] = []
    for scheme in ("https", "http"):
        prefix = f"{scheme}://{host}/"
        ranges += [prefix, prefix[:-1] + "0"]  # "0" sorts right after "/"
    row = await db.fetchone(
        "SELECT 1 FROM link_scans WHERE (url >= ? AND url < ?) OR (url >= ? AND url < ?) LIMIT 1",
        tuple(ranges),
    )
    return row is not None


class MemberLookups:
    """VirusTotal requests per member: `per_hour` in any rolling hour and
    `per_day` in any rolling day (MEMBER_DAY_SECONDS; not kept over a
    restart). A lookup needs one free (`grant`); a check's later requests are
    counted regardless (`spend`)."""

    def __init__(
        self,
        per_hour: int,
        per_day: int = 50,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.per_hour, self.per_day = per_hour, per_day
        self._clock = clock
        self._spent: dict[int, deque[float]] = {}  # member -> their requests' times, in order
        self._refused: dict[int, float] = {}  # member -> when their refusal was reported

    def _within(self, member: int, seconds: float) -> list[float]:
        """When `member`'s requests of the last `seconds` were sent, oldest first."""
        since = self._clock() - seconds
        return [t for t in self._spent.get(member, ()) if t > since]

    def grant(self, member: int, wanted: int) -> int:
        """How many of `wanted` lookups `member` may have now (spending them)."""
        now = self._clock()
        if len(self._spent) > 1000:
            for key in [k for k, v in self._spent.items() if v[-1] <= now - MEMBER_DAY_SECONDS]:
                del self._spent[key]
        spent = self._spent.setdefault(member, deque())
        while spent and spent[0] <= now - MEMBER_DAY_SECONDS:
            spent.popleft()
        hour = len(self._within(member, MEMBER_WINDOW_SECONDS))
        granted = max(0, min(wanted, self.per_hour - hour, self.per_day - len(spent)))
        spent.extend([now] * granted)
        if not spent:
            del self._spent[member]
        return granted

    def spend(self, member: int) -> None:
        """Count one more request of `member`, even past `per_hour`."""
        self._spent.setdefault(member, deque()).append(self._clock())

    def refund(self, member: int) -> None:
        """Give back `member`'s latest granted lookup (deferred before it was sent)."""
        spent = self._spent.get(member)
        if spent:
            spent.pop()
        if spent is not None and not spent:
            del self._spent[member]

    def free_in(self, member: int) -> float:
        """Seconds until `member` may have another lookup (0: now)."""
        if self.per_hour <= 0 or self.per_day <= 0:
            return MEMBER_WINDOW_SECONDS  # never: deferred checks try again an hour on
        frees = 0.0
        limits = ((self.per_hour, MEMBER_WINDOW_SECONDS), (self.per_day, MEMBER_DAY_SECONDS))
        for limit, seconds in limits:
            spent = self._within(member, seconds)
            if len(spent) >= limit:  # once the one `limit` back is out of the window
                frees = max(frees, spent[len(spent) - limit] + seconds)
        return max(0.0, frees - self._clock())

    def over(self, member: int) -> str:
        """Which of its limits `member` is over, for the log: the day's, else the hour's."""
        if len(self._within(member, MEMBER_DAY_SECONDS)) >= self.per_day:
            return f"member {member} over {self.per_day} requests a day"
        return f"member {member} over {self.per_hour} requests an hour"

    def first_refusal(self, member: int) -> bool:
        """True for the first refusal of `member` in an hour (to report it once)."""
        now = self._clock()
        self._refused = {k: t for k, t in self._refused.items() if t > now - MEMBER_WINDOW_SECONDS}
        if member in self._refused:
            return False
        self._refused[member] = now
        return True


class _PutOffFailed(Exception):
    """The due deferred checks couldn't be put off (the database refused,
    logged): the worker waits MIN_BACKOFF_SECONDS instead of picking the same
    due check again at once (a busy loop)."""


@dataclass
class _Analysis:
    """A submitted URL waiting for its next poll."""

    url: str
    analysis_id: str
    older: Score | None  # VirusTotal's previous result: the answer if this one fails
    polls: int = 0


class LinkScanner[T]:
    """Checks the links of submitted items (messages) in the background and
    calls `on_flagged(url, score, items, posts)` for a link scoring at least
    `threshold`, with every item that posted it while it was being checked and
    the posts of its deferred checks (`PostedLink`, made by `post_of` when an
    item's check is deferred). `describe` names an item in the log (a message:
    its id, channel and author); `link_bans` gives the banned links (None:
    none), never looked up. VirusTotal's own result is redone when a clean one
    is `rescan_clean_after_hours` old, a flagging one
    `rescan_flagged_after_days` (0: never). `on_given_up(posts, why)` gets
    checks given up for good (posts by link: left up, never checked).
    `resume` starts retrying deferred checks (after a restart)."""

    def __init__(
        self,
        db: Database,
        client: VirusTotalClient,
        on_flagged: Callable[[str, Score, list[T], list[PostedLink]], Awaitable[None]],
        *,
        post_of: Callable[[T], PostedLink],
        threshold: int,
        clean_days: int,
        min_malicious: int = 0,
        rescan_clean_after_hours: int = 24,
        rescan_flagged_after_days: int = 0,
        member_lookups_per_hour: int = 10,
        member_requests_per_day: int = 50,
        on_over_budget: Callable[[T, UncheckedLinks], Awaitable[None]] | None = None,
        on_given_up: Callable[[dict[str, list[PostedLink]], str], None] | None = None,
        skip_domains: Iterable[str] = (),
        describe: Callable[[T], str] = str,
        link_bans: Callable[[], LinkBans | None] = lambda: None,
        poll_delays: Iterable[float] = POLL_DELAYS,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db, self.client, self.on_flagged = db, client, on_flagged
        self.post_of = post_of
        self.on_given_up = on_given_up
        self.threshold, self.clean_days, self.min_malicious = threshold, clean_days, min_malicious
        self.rescan_clean_after = timedelta(hours=rescan_clean_after_hours)
        # None: a flagging result is never redone, acted on however old
        self.rescan_flagged_after = (
            timedelta(days=rescan_flagged_after_days) if rescan_flagged_after_days else None
        )
        self.member_lookups = MemberLookups(
            member_lookups_per_hour, member_requests_per_day, clock=clock
        )
        self.on_over_budget = on_over_budget
        self.skip_domains = frozenset(skip_domains)
        self.describe = describe
        self.link_bans = link_bans
        self.poll_delays = tuple(poll_delays)
        self._now, self._clock = now, clock
        self._waiting: dict[str, list[T]] = {}  # url being checked -> items that posted it
        self._charges: dict[str, int] = {}  # url being checked -> member its requests count for
        # Discord attachment being checked -> its latest signed link (is_discord_attachment)
        self._signed: dict[str, str] = {}
        self._pending: deque[tuple[int, str]] = deque()  # (member, url) to look up, in order
        self._polls: list[tuple[float, int, _Analysis]] = []  # heap: (due, tiebreak, analysis)
        self._order = itertools.count()
        self._wake = asyncio.Event()
        self._busy = False
        self._worker: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def is_malicious(self, score: Score) -> bool:
        return score.is_malicious(self.threshold, self.min_malicious)

    def submit(
        self,
        item: T,
        urls: Iterable[str],
        *,
        member: int,
        signed: Mapping[str, str] | None = None,
    ) -> None:
        """Check `item`'s links and their nested ones (not skipped, banned or
        unbanned ones) posted by `member`. `signed`: the
        Discord attachment links among `urls` as posted
        (`unmask.signed_cdn_urls`), what VirusTotal is asked about; those nested
        in `urls` are read from them (`nested_signed_cdn_urls`). Never waits."""
        carried: dict[str, str] = {}  # signed links as posted or carried, by file
        wanted = []
        bans = self.link_bans()
        candidates: dict[str, None] = {}
        for url in urls:
            candidates[url] = None
            carried.update(nested_signed_cdn_urls(url))
            if nested := [u for u in nested_urls(url) if u not in candidates]:
                log.info(
                    "VirusTotal: %s (%s) carries %s",
                    defang_url(url),
                    self.describe(item),
                    shown_links(nested),
                )
                candidates.update(dict.fromkeys(nested))
        carried.update(signed or {})  # a link posted as itself, not nested, wins
        for url in candidates:
            if is_skipped(url, self.skip_domains):
                log.info(
                    "VirusTotal: not checking %s (%s): skip-listed domain",
                    defang_url(url),
                    self.describe(item),
                )
            elif bans is not None and (ban := bans.find([url])) is not None:
                log.info(
                    "VirusTotal: not checking %s (%s): already banned (%s, %s)",
                    defang_url(url),
                    self.describe(item),
                    ban.label,
                    ban.origin,
                )
            elif bans is not None and bans.allowed(url):
                log.info(
                    "VirusTotal: not checking %s (%s): unbanned by a moderator",
                    defang_url(url),
                    self.describe(item),
                )
            else:
                wanted.append(url)
        new = []
        for url in wanted:
            if is_discord_attachment(url) and url in carried:
                self._signed[url] = carried[url]  # the latest signature lives longest
            if url in self._waiting:
                self._waiting[url].append(item)
                log.info(
                    "VirusTotal: %s (%s) already being checked: joins that check",
                    defang_url(url),
                    self.describe(item),
                )
            else:
                self._waiting[url] = [item]
                new.append(url)
        if new:
            self._spawn(self._admit(item, member, new))

    def resume(self) -> None:
        """Start (or wake) the worker: it retries the deferred checks that are due."""
        self._ensure_worker()
        self._wake.set()

    async def unchecked(self, message_ids: Iterable[int]) -> set[int]:
        """Those of `message_ids` (their `post_of` ids) posting a link still
        waiting for its verdict: being checked in memory, or deferred. All of
        them when the deferred ones can't be read (fail closed)."""
        wanted = set(message_ids)
        items = [item for waiting in self._waiting.values() for item in waiting]
        found = wanted & {self.post_of(item).message_id for item in items}
        ids = sorted(wanted - found)
        if not ids:
            return found
        marks = ",".join("?" * len(ids))
        try:
            rows = await self.db.fetchall(
                f"SELECT DISTINCT message_id FROM link_check_posts WHERE message_id IN ({marks})",
                ids,
            )
        except Exception:
            log.exception("reading the deferred VirusTotal checks failed")
            return wanted
        return found | {row["message_id"] for row in rows}

    async def drop_member(self, member: int) -> dict[str, list[PostedLink]]:
        """Stop spending the quota on `member`'s links (quarantined or banned):
        their deferred posts go, so does each deferred check no one else's post
        waits on (one someone else posted too is charged to its oldest
        remaining poster), and their links queued in memory but not yet sent
        that no one else posted (one someone else did stays queued, their post
        too). Checks already under way finish and act on their posts. Returns
        the posts of theirs no check covers any more, by link, for the caller
        to delete: unchecked, they'd stay up for good."""
        dropped: dict[str, list[PostedLink]] = {}
        queued = 0
        for entry in [e for e in self._pending if e[0] == member]:
            url = entry[1]
            items = self._waiting.get(url, [])
            posts = [self.post_of(item) for item in items]
            if all(post.author_id == member for post in posts):
                self._pending.remove(entry)
                self._waiting.pop(url, None)
                self._charges.pop(url, None)
                self._signed.pop(url, None)
                dropped.setdefault(url, []).extend(posts)
                queued += 1
        try:
            async with self.db.transaction():
                rows = await self.db.fetchall(
                    "SELECT url FROM link_checks_pending WHERE charge_member = ? "
                    "UNION SELECT url FROM link_check_posts WHERE author_id = ?",
                    (member, member),
                )
                deferred = await self.db.fetchall(
                    f"SELECT url, {POSTED_LINK_COLUMNS} FROM link_check_posts "
                    "WHERE author_id = ? ORDER BY posted_at, message_id",
                    (member,),
                )
                await self.db.execute("DELETE FROM link_check_posts WHERE author_id = ?", (member,))
                checks = 0
                for row in rows:
                    checks += await self.db.execute_count(
                        "DELETE FROM link_checks_pending WHERE url = ? AND NOT EXISTS "
                        "(SELECT 1 FROM link_check_posts p WHERE p.url = link_checks_pending.url)",
                        (row["url"],),
                    )
                await self.db.execute(
                    "UPDATE link_checks_pending SET charge_member = (SELECT p.author_id "
                    "FROM link_check_posts p WHERE p.url = link_checks_pending.url "
                    "ORDER BY p.posted_at, p.message_id LIMIT 1) WHERE charge_member = ?",
                    (member,),
                )
        except Exception:
            log.exception("dropping the deferred VirusTotal checks of member %s failed", member)
            deferred, checks = [], 0  # rolled back: their deferred posts are still checked
        for row in deferred:
            dropped.setdefault(row["url"], []).append(posted_link_of(row))
        log.info(
            "VirusTotal: dropped %d deferred check(s) and %d queued link(s) of member %s; "
            "%d post(s) of theirs no longer checked: %s",
            checks,
            queued,
            member,
            len({p.message_id for posts in dropped.values() for p in posts}),
            shown_links(dropped),
        )
        return dropped

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _admit(self, item: T, member: int, urls: list[str]) -> None:
        """Answer `urls` from the cache; queue the rest within `member`'s budget,
        deferring those past it, the most telling MESSAGE_LINKS_MAX at most
        (the others given up). `on_over_budget` hears of a message with links
        given up (its own or, for them, the member's oldest deferred ones)
        each time, of one with links only deferred once an hour."""
        uncached = await self._answer_cached(urls)
        given_up: list[str] = []
        ordered = len(uncached) > MESSAGE_LINKS_MAX
        if ordered:
            uncached = await self.check_order(uncached)
            uncached, given_up = uncached[:MESSAGE_LINKS_MAX], uncached[MESSAGE_LINKS_MAX:]
            self._give_up_extra(item, given_up)
        granted = self.member_lookups.grant(member, len(uncached))
        over: list[str] = []
        evicted: list[str] = []
        reason = ""
        if granted < len(uncached):
            if not ordered:
                uncached = await self.check_order(uncached)
            over = uncached[granted:]
            reason = self.member_lookups.over(member)
            log.info(
                "VirusTotal: %s: %d link(s) of %s deferred: %s",
                reason,
                len(over),
                self.describe(item),
                shown_links(over),
            )
            until = self._now() + timedelta(seconds=self.member_lookups.free_in(member))
            for url in over:
                # an eviction is reported with this message (on_over_budget)
                defer = self._defer(url, reason, until, charge_member=member, report_eviction=False)
                if gone := await defer:
                    evicted.append(gone)
        if self.on_over_budget is not None and (
            given_up or evicted or (over and self.member_lookups.first_refusal(member))
        ):
            unchecked = UncheckedLinks(tuple(over), tuple(given_up), tuple(evicted))
            try:
                await self.on_over_budget(item, unchecked)
            except Exception:
                log.exception("reporting deferred links failed")
        for url in uncached[:granted]:
            self._charges[url] = member
            await self._enqueue(member, url)
            log.info(
                "VirusTotal: queued %s (%s), %d waiting",
                defang_url(url),
                self.describe(item),
                len(self._pending),
            )

    async def _answer_cached(self, urls: list[str]) -> list[str]:
        """Answer `urls` from the cache; the ones it can't answer."""
        uncached = []
        for url in urls:
            try:
                score = await cached_score(
                    self.db,
                    url,
                    threshold=self.threshold,
                    clean_days=self.clean_days,
                    now=self._now(),
                    min_malicious=self.min_malicious,
                )
            except Exception:
                log.exception("link scan cache lookup of %s failed", defang_url(url))
                score = None
            if score is None:
                uncached.append(url)
            else:
                await self._finish(url, score, cached=True)
        return uncached

    def _give_up_extra(self, item: T, urls: list[str]) -> None:
        """Give up `item`'s links past MESSAGE_LINKS_MAX (logged): never looked
        up for it. One another message posted meanwhile (it joined the check
        before this) is still checked, as that message's own: admitted anew
        for its poster, never dropped with `item`."""
        message_id = self.post_of(item).message_id
        handed: list[tuple[T, str]] = []
        for url in urls:
            waiting = self._waiting.pop(url, [])
            others = [p for p in waiting if self.post_of(p).message_id != message_id]
            if others:
                self._waiting[url] = others
                handed.append((others[0], url))
            else:
                self._signed.pop(url, None)
        log.warning(
            "VirusTotal: gave up on %d link(s) of %s: over %d in one message: %s",
            len(urls),
            self.describe(item),
            MESSAGE_LINKS_MAX,
            shown_links(urls),
        )
        for other, url in handed:
            log.info(
                "VirusTotal: %s (%s) still checked: posted there too",
                defang_url(url),
                self.describe(other),
            )
            self._spawn(self._admit(other, self.post_of(other).author_id, [url]))

    async def check_order(self, urls: list[str]) -> list[str]:
        """`urls` (of one message), the most telling first: hosts never checked
        before, then one link per host before a host's second, then from the
        ends of the message inwards (decoys pad the start or the end)."""
        hosts = [host_of(u) or "" for u in urls]
        checked = set()
        for host in set(hosts):
            try:
                if await host_checked(self.db, host):
                    checked.add(host)
            except Exception:
                log.exception("link scan host lookup failed")
        seen: Counter[str] = Counter()
        nth = []  # how many earlier links of the message share the link's host
        for host in hosts:
            nth.append(seen[host])
            seen[host] += 1
        last = len(urls) - 1

        def key(i: int) -> tuple[bool, int, int]:
            return (hosts[i] in checked, nth[i], min(i, last - i))

        return [urls[i] for i in sorted(range(len(urls)), key=key)]

    async def _enqueue(self, member: int, url: str) -> None:
        """Queue `url`; a full queue spills one link to the database first."""
        spilled = None
        if len(self._pending) >= QUEUE_MAX:
            spilled = self._spill_victim(member)
            self._pending.remove(spilled)
        self._pending.append((member, url))
        self._ensure_worker()
        self._wake.set()
        if spilled is not None:
            log.warning(
                "VirusTotal queue full (%d links): %s of member %s deferred, checked later",
                QUEUE_MAX,
                defang_url(spilled[1]),
                spilled[0],
            )
            await self._defer(spilled[1], "queue full", self._now(), refund=True)

    def _spill_victim(self, member: int) -> tuple[int, str]:
        """The queued link to defer for a new one of `member`: their own oldest,
        else the oldest of the member with the most waiting."""
        own = next((entry for entry in self._pending if entry[0] == member), None)
        if own is not None:
            return own
        counts = Counter(m for m, _ in self._pending)
        busiest = max(counts, key=lambda m: counts[m])
        return next(entry for entry in self._pending if entry[0] == busiest)

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work())

    async def _work(self) -> None:
        """Due polls first (an analysis is closer to a verdict), then queued
        links, then due deferred checks; otherwise sleep until the next poll, the
        next deferred check or a new link."""
        while True:
            self._wake.clear()  # before looking: a link queued meanwhile wakes it
            self._busy = True
            try:
                step = await self._next_step()
                if step is not None:
                    await step
                    continue
                idle = await self._idle_seconds()
            except _PutOffFailed:
                idle = MIN_BACKOFF_SECONDS
            except Exception:  # never stop the worker: polls would wait forever
                log.exception("VirusTotal link check step failed")
                idle = MIN_BACKOFF_SECONDS
            finally:
                self._busy = False
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), idle)

    async def _next_step(self) -> Coroutine[Any, Any, None] | None:
        if self._polls and self._polls[0][0] <= self._clock():
            _, _, analysis = heapq.heappop(self._polls)
            return self._poll(analysis)
        if self._pending:
            _, url = self._pending.popleft()
            return self._lookup(url)
        due = await self._due_deferred()
        return None if due is None else self._retry(*due)

    async def _deferred_rows(self, *, due: bool) -> list[Any]:
        """Deferred checks not being checked in memory: the due ones that
        failed least first (checks made to fail can't starve a later link),
        then oldest first; else all by when they are due. [] when reading
        fails."""
        checking = set(self._waiting)  # as of the query: it may change meanwhile
        if due:
            sql = (
                "SELECT url, charge_member, signed_url, next_try_at FROM link_checks_pending "
                "WHERE next_try_at <= ? ORDER BY attempts, created_at, rowid LIMIT ?"
            )
            params: tuple[Any, ...] = (self._now().isoformat(), len(checking) + 1)
        else:
            sql = (
                "SELECT url, charge_member, next_try_at FROM link_checks_pending "
                "ORDER BY next_try_at LIMIT ?"
            )
            params = (len(checking) + 1,)
        try:
            rows = await self.db.fetchall(sql, params)
        except Exception:
            log.exception("reading the deferred VirusTotal checks failed")
            return []
        return [row for row in rows if row["url"] not in checking]

    async def _due_deferred(self) -> tuple[str, int | None, str | None] | None:
        """The oldest due deferred check: (url, member to charge, signed link)."""
        rows = await self._deferred_rows(due=True)
        if not rows:
            return None
        return rows[0]["url"], rows[0]["charge_member"], rows[0]["signed_url"]

    async def _idle_seconds(self) -> float | None:
        """How long the worker may sleep: until the next poll or deferred check
        (None: until woken)."""
        waits = []
        if self._polls:
            waits.append(self._polls[0][0] - self._clock())
        if rows := await self._deferred_rows(due=False):
            due = datetime.fromisoformat(rows[0]["next_try_at"])
            waits.append((due - self._now()).total_seconds())
        return max(0.0, min(waits)) if waits else None

    async def _retry(self, url: str, charge_member: int | None, signed_url: str | None) -> None:
        """Check deferred `url` (signed: `signed_url`) again (spending its
        poster's lookup first). While VirusTotal can't be asked, or the member
        is over their requests, every due check (of that member) is put off at
        once; raises _PutOffFailed when that can't be written."""
        if url in self._waiting:
            return  # checked in memory meanwhile: its verdict covers the deferred posts
        if (wait := self._capacity_wait()) is not None:
            if not await self._put_off(*wait):
                raise _PutOffFailed
            return
        if charge_member is not None and not self.member_lookups.grant(charge_member, 1):
            per_hour = self.member_lookups.per_hour
            until = self._now() + timedelta(seconds=self.member_lookups.free_in(charge_member))
            reason = f"member {charge_member} over {per_hour} requests an hour"
            if not await self._put_off(reason, until, member=charge_member):
                raise _PutOffFailed
            return
        log.info("VirusTotal: retrying deferred %s", defang_url(url))
        self._waiting[url] = []
        if charge_member is not None:
            self._charges[url] = charge_member
        if signed_url is not None:
            self._signed[url] = signed_url
        await self._lookup(url)

    async def _put_off(self, reason: str, until: datetime, *, member: int | None = None) -> bool:
        """Put off every due deferred check (of `member`, when given) until
        `until` in one statement; those first deferred over DEFERRED_MAX_AGE ago
        are given up instead (logged, `on_given_up`). False when the database
        refused (logged): nothing was put off."""
        now = self._now()
        due = "next_try_at <= ?" + ("" if member is None else " AND charge_member = ?")
        params = (now.isoformat(), *(() if member is None else (member,)))
        oldest = (now - DEFERRED_MAX_AGE).isoformat()
        given_up: list[tuple[str, str, list[PostedLink]]] = []
        try:
            async with self.db.transaction():
                rows = await self.db.fetchall(
                    f"SELECT url, created_at FROM link_checks_pending WHERE {due} "
                    "AND created_at < ?",
                    (*params, oldest),
                )
                for row in rows:
                    if row["url"] in self._waiting:
                        continue  # its check in memory takes its posts
                    posts = await deferred_posts(self.db, row["url"])
                    given_up.append((row["url"], row["created_at"], posts))
                    await self.db.execute(
                        "DELETE FROM link_checks_pending WHERE url = ?", (row["url"],)
                    )
                put_off = await self.db.execute_count(
                    f"UPDATE link_checks_pending SET next_try_at = ? WHERE {due}",
                    (until.isoformat(), *params),
                )
        except Exception:
            log.exception("putting off the deferred VirusTotal checks failed")
            return False
        for url, created, posts in given_up:
            log.warning(
                "VirusTotal: gave up on %s (posted by %s): deferred since %s, %s",
                defang_url(url),
                "; ".join(map(str, posts)) or "no one",
                datetime.fromisoformat(created).isoformat(timespec="seconds"),
                reason,
            )
        self._report_given_up({url: posts for url, _, posts in given_up}, self._aged_out(reason))
        log.info(
            "VirusTotal: %d deferred check(s)%s put off until %s: %s",
            put_off,
            "" if member is None else f" of member {member}",
            until.isoformat(timespec="seconds"),
            reason,
        )
        return True

    @staticmethod
    def _aged_out(reason: str) -> str:
        """Why a check deferred over DEFERRED_MAX_AGE is given up, for `on_given_up`."""
        return f"deferred over {DEFERRED_MAX_AGE.days} days, last: {reason}"

    def _report_given_up(self, posts: dict[str, list[PostedLink]], why: str) -> None:
        """Hand checks given up for good (`posts` by link: left up, never
        checked) to `on_given_up`; nothing when no post is left."""
        posts = {url: found for url, found in posts.items() if found}
        if not posts or self.on_given_up is None:
            return
        try:
            self.on_given_up(posts, why)
        except Exception:
            log.exception("reporting given-up VirusTotal checks failed")

    def _capacity_wait(self) -> tuple[str, datetime] | None:
        """Why VirusTotal can't be asked now and until when: a spent quota or
        the pause after a 429; None when it can."""
        budget = self.client.budget
        if (resets := budget.spent_until()) is not None:
            return "VirusTotal quota spent", max(resets, self._now() + QUOTA_WAIT_MIN)
        if (pause := budget.paused_for()) > 0:
            return "VirusTotal paused us (429)", self._now() + timedelta(seconds=pause)
        return None

    async def _lookup(self, url: str) -> None:
        try:
            if (target := await self._target(url)) is None:
                await self._unfetchable(url)
                return
            if (wait := self._capacity_wait()) is not None:
                await self._defer(url, *wait, refund=True)
                return
            report = await self.client.lookup(target)
            if report is None:
                await self._done(url, None)
                return
            score = report.score
            if score is not None and self._fresh(score, report.analysed):
                if self.is_malicious(score):
                    log.info(
                        "VirusTotal: %s flagged by its result of %s: not rescanned",
                        defang_url(url),
                        analysed_on(report.analysed),
                    )
                await self._done(url, score)
                return
            fallback = self._fallback(score)
            if fallback is not None and self.client.budget.left_today() <= RESCAN_RESERVE:
                log.info(
                    "VirusTotal: old result kept for %s: requests left today are for new links",
                    defang_url(url),
                )
                await self._done(url, fallback)  # an old result, not the last requests
                return
            if score is not None:
                log.info(
                    "VirusTotal: rescanning %s (old result %s of %s)",
                    defang_url(url),
                    score,
                    analysed_on(report.analysed),
                )
            self._charge(url)
            analysis_id = await self.client.submit(target)
            if analysis_id is None:
                await self._done(url, fallback)
                return
            self._schedule(_Analysis(url, analysis_id, score))
        except Exception:
            log.exception("VirusTotal link check of %s failed", defang_url(url))
            await self._no_verdict(url)

    async def _target(self, url: str) -> str | None:
        """The URL VirusTotal is asked about for `url`: itself, a Discord
        attachment's signed link (posted with it, else its deferred check's);
        None when that has no live one."""
        if not is_discord_attachment(url):
            return url
        if url not in self._signed:
            row = await self.db.fetchone(
                "SELECT signed_url FROM link_checks_pending WHERE url = ?", (url,)
            )
            if row is not None and row["signed_url"] is not None:
                self._signed[url] = row["signed_url"]
        signed = self._signed.get(url)
        if signed is None or signature_expired(signed, self._now()):
            return None
        return signed

    async def _unfetchable(self, url: str) -> None:
        """Give up the check of Discord attachment `url` (and its deferred
        posts): no live signed link, VirusTotal would only get an error page.
        An expired one's posts go to `on_given_up`: an uploaded file still
        shows in its message (Discord signs it anew); a link never signed
        leads to nothing."""
        items = self._waiting.pop(url, [])
        if (member := self._charges.pop(url, None)) is not None:
            self.member_lookups.refund(member)  # its lookup is never sent
        signed = self._signed.pop(url, None)
        posts = await self._take_deferred(url)
        log.warning(
            "VirusTotal: gave up on %s (posted by %s): %s",
            defang_url(url),
            "; ".join([*map(self.describe, items), *map(str, posts)]) or "no one",
            "Discord attachment without a signed link"
            if signed is None
            else "its signed link expired (Discord serves the file no more)",
        )
        if signed is not None:
            posted = [*map(self.post_of, items), *posts]
            self._report_given_up({url: posted}, "its signed Discord link expired")

    def _fallback(self, older: Score | None) -> Score | None:
        """VirusTotal's older result as the answer when a new one can't be had:
        only a clean one. An old flagging one (resubmitted: past
        `rescan_flagged_after_days`) is no verdict (retried), never acted on:
        the site may have been cleaned up since."""
        return None if older is None or self.is_malicious(older) else older

    def _charge(self, url: str) -> None:
        """Count a request for `url`'s check against its member."""
        if (member := self._charges.get(url)) is not None:
            self.member_lookups.spend(member)

    def _fresh(self, score: Score, analysed: datetime | None) -> bool:
        """VirusTotal's result `score` (of `analysed`) is the answer, not redone."""
        if self.is_malicious(score):
            if self.rescan_flagged_after is None:
                return True  # acted on however old
            max_age = self.rescan_flagged_after
        else:
            max_age = self.rescan_clean_after
        return analysed is not None and self._now() - analysed < max_age

    def _schedule(self, analysis: _Analysis) -> None:
        due = self._clock() + self.poll_delays[analysis.polls]
        heapq.heappush(self._polls, (due, next(self._order), analysis))

    async def _poll(self, analysis: _Analysis) -> None:
        try:
            self._charge(analysis.url)
            state = await self.client.poll(analysis.analysis_id)
            fallback = self._fallback(analysis.older)
            if isinstance(state, Score):
                await self._done(analysis.url, state if state.engines else fallback)
                return
            analysis.polls += 1
            if state == "pending" and analysis.polls < len(self.poll_delays):
                self._schedule(analysis)
                return
            if state == "pending":
                log.info(
                    "VirusTotal analysis %s of %s not done after %d polls",
                    analysis.analysis_id,
                    defang_url(analysis.url),
                    analysis.polls,
                )
            await self._done(analysis.url, fallback)
        except Exception:
            log.exception("VirusTotal analysis poll for %s failed", defang_url(analysis.url))
            await self._no_verdict(analysis.url)

    async def _done(self, url: str, score: Score | None) -> None:
        """Store VirusTotal's answer and act on it; no answer defers the check.
        A clean one for a Discord attachment isn't stored: VirusTotal may have
        got an error page, not the file."""
        if score is None:
            await self._no_verdict(url)
            return
        if is_discord_attachment(url) and not self.is_malicious(score):
            await self._finish(url, score)
            return
        await store_score(
            self.db,
            url,
            score,
            threshold=self.threshold,
            clean_days=self.clean_days,
            now=self._now(),
            min_malicious=self.min_malicious,
        )
        await self._finish(url, score)

    async def _no_verdict(self, url: str) -> None:
        """The check of `url` ended without a verdict: deferred until VirusTotal
        can be asked again, or retried later (a failure)."""
        log.info("VirusTotal: no verdict for %s", defang_url(url))
        if (wait := self._capacity_wait()) is not None:
            await self._defer(url, *wait)
        else:
            await self._defer(url, "no verdict")

    async def _defer(
        self,
        url: str,
        reason: str,
        until: datetime | None = None,
        *,
        charge_member: int | None = None,
        refund: bool = False,
        report_eviction: bool = True,
    ) -> str | None:
        """Keep the check of `url` and its posts in the database, retried from
        `until` (None: a failure, retried after RETRY_FIRST doubling with each
        one up to RETRY_MAX); given up once deferred over DEFERRED_MAX_AGE.
        When new and its member has MEMBER_DEFERRED_MAX deferred already, their
        oldest is given up for it (a flood of links can't push out the latest,
        likeliest the real one); returns that one's URL. The row's member is
        the one the check's requests counted for, else `charge_member`;
        `refund`: the lookup granted them wasn't sent. A check given up goes
        to `on_given_up` with its posts; an evicted one too, unless
        `report_eviction` is False (_admit reports it with the new message)."""
        items = self._waiting.pop(url, [])
        member = self._charges.pop(url, None)
        signed = self._signed.pop(url, None)
        if member is None:
            member = charge_member
        elif refund:
            self.member_lookups.refund(member)
        posters = "; ".join(map(self.describe, items)) or "posted earlier"
        now = self._now()
        evicted: tuple[str, list[PostedLink]] | None = None
        try:
            posts = [self.post_of(item) for item in items]
            async with self.db.transaction():
                row = await self.db.fetchone(
                    "SELECT created_at, attempts FROM link_checks_pending WHERE url = ?", (url,)
                )
                created = datetime.fromisoformat(row["created_at"]) if row else now
                attempts = row["attempts"] if row else 0
                if until is None:
                    attempts += 1
                    until = now + min(RETRY_MAX, RETRY_FIRST * 2 ** min(attempts - 1, 16))
                if row is None:
                    evicted = await self._evict_oldest(member)
                if now - created > DEFERRED_MAX_AGE:
                    earlier = await deferred_posts(self.db, url)
                    await self.db.execute("DELETE FROM link_checks_pending WHERE url = ?", (url,))
                else:
                    earlier = None
                    await self.db.execute(
                        "INSERT INTO link_checks_pending "
                        "(url, created_at, attempts, next_try_at, charge_member, signed_url) "
                        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (url) DO UPDATE SET "
                        "attempts = excluded.attempts, next_try_at = excluded.next_try_at, "
                        "charge_member = excluded.charge_member, signed_url = "
                        "coalesce(excluded.signed_url, link_checks_pending.signed_url)",
                        (url, created.isoformat(), attempts, until.isoformat(), member, signed),
                    )
                    await self.db.executemany(
                        "INSERT OR IGNORE INTO link_check_posts (url, guild_id, channel_id, "
                        "message_id, author_id, posted_at, staff) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                url,
                                p.guild_id,
                                p.channel_id,
                                p.message_id,
                                p.author_id,
                                p.posted_at.isoformat(),
                                int(p.staff),
                            )
                            for p in posts
                        ],
                    )
        except Exception:
            log.exception(
                "deferring the VirusTotal check of %s (%s) failed", defang_url(url), posters
            )
            return None
        if evicted is not None:
            log.warning(
                "VirusTotal: gave up on %s (posted by %s): member %s has %d deferred checks "
                "already, the oldest makes room for %s (%s)",
                defang_url(evicted[0]),
                "; ".join(map(str, evicted[1])) or "no one",
                member,
                MEMBER_DEFERRED_MAX,
                defang_url(url),
                posters,
            )
            if report_eviction:
                self._report_given_up(
                    {evicted[0]: evicted[1]},
                    f"its member had {MEMBER_DEFERRED_MAX} checks deferred already: "
                    f"the oldest made room for a newer one, deferred: {reason}",
                )
        if earlier is not None:
            given_up = "; ".join([*map(str, earlier), *map(self.describe, items)]) or "no one"
            log.warning(
                "VirusTotal: gave up on %s (posted by %s): deferred since %s, %s",
                defang_url(url),
                given_up,
                created.isoformat(timespec="seconds"),
                reason,
            )
            self._report_given_up({url: [*earlier, *posts]}, self._aged_out(reason))
        else:
            log.info(
                "VirusTotal: deferred %s (%s) until %s: %s",
                defang_url(url),
                posters,
                until.isoformat(timespec="seconds"),
                reason,
            )
        return None if evicted is None else evicted[0]

    async def _evict_oldest(self, member: int | None) -> tuple[str, list[PostedLink]] | None:
        """When `member` has MEMBER_DEFERRED_MAX deferred checks, remove their
        oldest (not one being checked in memory): its URL and posts. In the
        caller's transaction."""
        if member is None:
            return None
        rows = await self.db.fetchall(
            "SELECT url FROM link_checks_pending WHERE charge_member = ? "
            "ORDER BY created_at, rowid",
            (member,),
        )
        if len(rows) < MEMBER_DEFERRED_MAX:
            return None
        oldest = next((r["url"] for r in rows if r["url"] not in self._waiting), None)
        if oldest is None:
            return None
        posts = await deferred_posts(self.db, oldest)
        await self.db.execute("DELETE FROM link_checks_pending WHERE url = ?", (oldest,))
        return oldest, posts

    async def _take_deferred(self, url: str) -> list[PostedLink]:
        """The deferred posts of `url`, its deferred check done (removed)."""
        try:
            async with self.db.transaction():
                posts = await deferred_posts(self.db, url)
                await self.db.execute("DELETE FROM link_checks_pending WHERE url = ?", (url,))
        except Exception:
            log.exception("reading the deferred posts of %s failed", defang_url(url))
            return []
        return posts

    async def _finish(self, url: str, score: Score, *, cached: bool = False) -> None:
        items = self._waiting.pop(url, [])
        self._charges.pop(url, None)
        self._signed.pop(url, None)
        posts = await self._take_deferred(url)
        source = " (cached)" if cached else ""
        deferred = f", and {len(posts)} deferred post(s)" if posts else ""
        if not self.is_malicious(score):
            log.info("VirusTotal clean %s: %s%s%s", score, defang_url(url), source, deferred)
            return
        posters = "; ".join([*map(self.describe, items), *map(str, posts)])
        log.info(
            "VirusTotal flagged %s >= %d: %s posted by %s%s",
            score,
            self.threshold,
            defang_url(url),
            posters or "no one still waiting",
            source,
        )
        if not items and not posts:
            return
        try:
            await self.on_flagged(url, score, items, posts)
        except Exception:
            log.exception("acting on the flagged link %s failed", defang_url(url))

    async def wait_idle(self) -> None:
        """Until every submitted link is checked (and acted on) or deferred to
        later, and no deferred check is due."""
        while True:
            if self._tasks:
                await asyncio.gather(*self._tasks, return_exceptions=True)
            elif self._pending or self._polls or self._busy:
                await asyncio.sleep(0.001)
            elif await self._due_deferred() is not None:
                self.resume()
                await asyncio.sleep(0.001)
            else:
                return

    async def close(self) -> None:
        """Stop, deferring the links still waiting (checked after a restart)."""
        tasks = [*self._tasks, *([self._worker] if self._worker else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._worker = None
        self._pending.clear()
        self._polls.clear()
        for url in list(self._waiting):
            await self._defer(url, "shutting down", self._now())
        await self.client.close()


# link_check_posts' columns `posted_link_of` reads
POSTED_LINK_COLUMNS = "guild_id, channel_id, message_id, author_id, posted_at, staff"


def posted_link_of(row: Any) -> PostedLink:
    """The post a link_check_posts row (POSTED_LINK_COLUMNS) keeps."""
    return PostedLink(
        row["guild_id"],
        row["channel_id"],
        row["message_id"],
        row["author_id"],
        datetime.fromisoformat(row["posted_at"]),
        bool(row["staff"]),
    )


async def deferred_posts(db: Database, url: str) -> list[PostedLink]:
    """The posts of `url`'s deferred check, oldest first."""
    rows = await db.fetchall(
        f"SELECT {POSTED_LINK_COLUMNS} FROM link_check_posts WHERE url = ? "
        "ORDER BY posted_at, message_id",
        (url,),
    )
    return [posted_link_of(r) for r in rows]


def build_link_scanner[T](
    config: VirusTotalConfig,
    db: Database,
    on_flagged: Callable[[str, Score, list[T], list[PostedLink]], Awaitable[None]],
    *,
    post_of: Callable[[T], PostedLink],
    on_over_budget: Callable[[T, UncheckedLinks], Awaitable[None]] | None = None,
    on_given_up: Callable[[dict[str, list[PostedLink]], str], None] | None = None,
    on_quota_spent: Callable[[SpentQuota], None] | None = None,
    on_key_refused: Callable[[int], None] | None = None,
    describe: Callable[[T], str] = str,
    link_bans: Callable[[], LinkBans | None] = lambda: None,
) -> LinkScanner[T]:
    """The scanner `[virustotal]` describes (its api_key set)."""
    budget = RequestBudget(
        config.requests_per_minute,
        config.requests_per_day,
        config.requests_per_month,
        db=db,
        on_spent=on_quota_spent,
    )
    return LinkScanner(
        db,
        VirusTotalClient(config.api_key, budget, on_refused=on_key_refused),
        on_flagged,
        post_of=post_of,
        threshold=config.threshold,
        clean_days=config.clean_cache_days,
        min_malicious=config.min_malicious,
        rescan_clean_after_hours=config.rescan_clean_after_hours,
        rescan_flagged_after_days=config.rescan_flagged_after_days,
        member_lookups_per_hour=config.member_lookups_per_hour,
        member_requests_per_day=config.member_requests_per_day,
        on_over_budget=on_over_budget,
        on_given_up=on_given_up,
        skip_domains=config.skip_domains,
        describe=describe,
        link_bans=link_bans,
    )
