"""VirusTotal link checks (API v3): links members post are looked up and the
poster is quarantined when enough engines flag one.

One URL, in steps (`VirusTotalClient`):
  lookup  GET /urls/{id} (id: the URL base64url-encoded, no padding)
  submit  POST /urls, when VirusTotal doesn't know the URL or its analysis is
          old: a flagging one past STALE_DAYS, a clean one past RESCAN_AFTER
          (a site turns malicious after it was first scanned)
  poll    GET /analyses/{id}, after each of POLL_DELAYS until "completed"
          (the older analysis is the fallback)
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

`LinkScanner` keeps all this off on_message: `submit` only schedules, and a
message stays up while its links wait. It skips SKIP_DOMAINS (and subdomains)
and links a ban covers (vezina.moderation.linkbans: known bad, acted on without
VirusTotal), answers every link of a message from the `link_scans` cache (a
clean result for `clean_cache_days`, a malicious one for good), and dedupes
links being checked: every message posting the same link waits on one lookup,
and `on_flagged` gets them all. Links the cache can't answer cost their poster
one of `member_lookups_per_hour`. When a message has more such links than the
member may spend, the most telling go first, so decoys can't hide the real
link: hosts never checked before, one link per host, the message's first and
last links. One worker sends the requests; an analysis waits for its next poll
in a schedule, not in the worker. At most QUEUE_MAX links wait in memory.

No link is dropped: a check that can't run now is deferred to the database
(`link_checks_pending`, one row per URL with every message that posted it,
`PostedLink`, in `link_check_posts`), so a restart doesn't lose it either. It
is deferred when the queue is full (the poster's own oldest link spills, else
one of the member with the most waiting), the member is over their hourly
lookups (until a lookup frees up; `on_over_budget` once an hour), the quota
is spent (until it resets), VirusTotal paused us (429, until the pause ends),
or a check ends without a verdict (retried after RETRY_FIRST, doubling up to
RETRY_MAX). The worker retries due checks, oldest first, when the in-memory
queue is empty; a check that has to be deferred again over DEFERRED_MAX_AGE
after its first deferral is given up (logged). A verdict on a URL covers its deferred posts:
`on_flagged` gets them beside the messages still in memory. Every log line
about a message's links names them (defanged, `shown_links`).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import heapq
import itertools
import json
import logging
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import httpx

from vezina.config import TWITTER_PROXIES, VirusTotalConfig
from vezina.db import Database
from vezina.linkfix.rewrite import EMBED_PROXIES
from vezina.moderation.detectors import domain_matches
from vezina.moderation.evidence import defang

if TYPE_CHECKING:
    from vezina.moderation.linkbans import LinkBans  # it imports this module

log = logging.getLogger(__name__)

API = "https://www.virustotal.com/api/v3"
REQUEST_SECONDS = 20.0
STALE_DAYS = 30  # a flagging analysis older than this is redone
RESCAN_AFTER = timedelta(days=1)  # a clean analysis older than this is redone
RESCAN_RESERVE = 50  # requests a day kept for unknown links: no rescans past this
POLL_DELAYS = (15.0, 30.0, 60.0, 60.0)  # seconds before each poll of a new analysis
MIN_BACKOFF_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 3600.0
QUEUE_MAX = 200  # links waiting for VirusTotal in memory (more are deferred)
MEMBER_WINDOW_SECONDS = 3600.0  # member_lookups_per_hour's hour
QUOTA_KV_KEY = "virustotal_quota"  # kv: the day's and month's request counts
RETRY_FIRST = timedelta(minutes=5)  # a check without a verdict is retried after this...
RETRY_MAX = timedelta(hours=6)  # ...doubling up to this
# a spent quota's reset is waited for at least this long (in case the budget's
# day and the scanner's clock disagree: never a busy loop)
QUOTA_WAIT_MIN = timedelta(minutes=1)
DEFERRED_MAX_AGE = timedelta(days=7)  # a check deferred this long is given up
LINKS_SHOWN = 5  # links named in one log line, then "+N more"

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
        # Discord, GIFs, social media
        "discord.com",
        "discord.gg",
        "discordapp.com",
        "discordapp.net",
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
        "tumblr.com",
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
        "google.com",
        "apple.com",
        "spotify.com",
        "imdb.com",
        "github.com",
        *EMBED_FIXER_DOMAINS,
        *TWITTER_PROXIES,
        *EMBED_PROXIES,
        *(proxy for proxy, _ in EMBED_PROXIES.values()),
    }
)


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


def is_skipped(url: str, extra: Iterable[str] = ()) -> bool:
    """Whether `url` is on a skipped site (or has no host to look up)."""
    host = host_of(url)
    if not host:
        return True
    return domain_matches(host, SKIP_DOMAINS | frozenset(extra)) is not None


def shown_links(urls: Iterable[str], limit: int = LINKS_SHOWN) -> str:
    """`urls` for a log line: defanged, comma-separated, the first `limit`
    then "+N more"."""
    urls = list(urls)
    shown = [defang(url) for url in urls[:limit]]
    if len(urls) > limit:
        shown.append(f"+{len(urls) - limit} more")
    return ", ".join(shown)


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
    """Owns an httpx client (created on first use, closed by `close`)."""

    def __init__(
        self, api_key: str, budget: RequestBudget, http: httpx.AsyncClient | None = None
    ) -> None:
        self._api_key = api_key
        self.budget = budget
        self._http = http
        self._answered = False  # the first answer tells whether the key works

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
        if not self._answered:
            self._answered = True
            if response.status_code in (401, 403):
                log.warning(
                    "VirusTotal refused the API key (HTTP %s): link checks fail until it is fixed",
                    response.status_code,
                )
        if response.status_code == 429:
            pause = self.budget.rate_limited()
            log.warning("VirusTotal quota exceeded (429): pausing lookups for %.0f s", pause)
            return None
        self.budget.succeeded()
        return response

    async def lookup(self, url: str) -> UrlReport | None:
        """VirusTotal's last analysis of `url` (UrlReport(None): it has none);
        None when the request failed or the quota is spent."""
        shown = defang(url)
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
        shown = defang(url)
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
    """New VirusTotal lookups per member: `per_hour` in any rolling hour."""

    def __init__(self, per_hour: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_hour = per_hour
        self._clock = clock
        self._spent: dict[int, deque[float]] = {}
        self._refused: dict[int, float] = {}  # member -> when their refusal was reported

    def grant(self, member: int, wanted: int) -> int:
        """How many of `wanted` lookups `member` may have now (spending them)."""
        now = self._clock()
        if len(self._spent) > 1000:
            for key in [k for k, v in self._spent.items() if v[-1] <= now - MEMBER_WINDOW_SECONDS]:
                del self._spent[key]
        spent = self._spent.setdefault(member, deque())
        while spent and spent[0] <= now - MEMBER_WINDOW_SECONDS:
            spent.popleft()
        granted = max(0, min(wanted, self.per_hour - len(spent)))
        spent.extend([now] * granted)
        if not spent:
            del self._spent[member]
        return granted

    def free_in(self, member: int) -> float:
        """Seconds until `member` may have another lookup (0: now)."""
        if self.per_hour <= 0:
            return MEMBER_WINDOW_SECONDS  # never: deferred checks try again an hour on
        spent = self._spent.get(member, deque())
        if len(spent) < self.per_hour:
            return 0.0
        frees = spent[len(spent) - self.per_hour] + MEMBER_WINDOW_SECONDS
        return max(0.0, frees - self._clock())

    def first_refusal(self, member: int) -> bool:
        """True for the first refusal of `member` in an hour (to report it once)."""
        now = self._clock()
        self._refused = {k: t for k, t in self._refused.items() if t > now - MEMBER_WINDOW_SECONDS}
        if member in self._refused:
            return False
        self._refused[member] = now
        return True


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
    none), never looked up. `resume` starts retrying deferred checks (after a
    restart)."""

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
        member_lookups_per_hour: int = 10,
        on_over_budget: Callable[[T], Awaitable[None]] | None = None,
        skip_domains: Iterable[str] = (),
        describe: Callable[[T], str] = str,
        link_bans: Callable[[], LinkBans | None] = lambda: None,
        poll_delays: Iterable[float] = POLL_DELAYS,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db, self.client, self.on_flagged = db, client, on_flagged
        self.post_of = post_of
        self.threshold, self.clean_days, self.min_malicious = threshold, clean_days, min_malicious
        self.member_lookups = MemberLookups(member_lookups_per_hour, clock=clock)
        self.on_over_budget = on_over_budget
        self.skip_domains = frozenset(skip_domains)
        self.describe = describe
        self.link_bans = link_bans
        self.poll_delays = tuple(poll_delays)
        self._now, self._clock = now, clock
        self._waiting: dict[str, list[T]] = {}  # url being checked -> items that posted it
        self._pending: deque[tuple[int, str]] = deque()  # (member, url) to look up, in order
        self._polls: list[tuple[float, int, _Analysis]] = []  # heap: (due, tiebreak, analysis)
        self._order = itertools.count()
        self._wake = asyncio.Event()
        self._busy = False
        self._worker: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def is_malicious(self, score: Score) -> bool:
        return score.is_malicious(self.threshold, self.min_malicious)

    def submit(self, item: T, urls: Iterable[str], *, member: int) -> int:
        """Check `item`'s links (not skipped or banned ones) posted by `member`;
        returns how many. Never waits."""
        wanted = []
        bans = self.link_bans()
        for url in dict.fromkeys(urls):
            if is_skipped(url, self.skip_domains):
                log.info(
                    "VirusTotal: not checking %s (%s): skip-listed domain",
                    defang(url),
                    self.describe(item),
                )
            elif bans is not None and (ban := bans.find([url])) is not None:
                log.info(
                    "VirusTotal: not checking %s (%s): already banned (%s, %s)",
                    defang(url),
                    self.describe(item),
                    ban.label,
                    ban.origin,
                )
            else:
                wanted.append(url)
        new = []
        for url in wanted:
            if url in self._waiting:
                self._waiting[url].append(item)
                log.info(
                    "VirusTotal: %s (%s) already being checked: joins that check",
                    defang(url),
                    self.describe(item),
                )
            else:
                self._waiting[url] = [item]
                new.append(url)
        if new:
            self._spawn(self._admit(item, member, new))
        return len(wanted)

    def resume(self) -> None:
        """Start (or wake) the worker: it retries the deferred checks that are due."""
        self._ensure_worker()
        self._wake.set()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _admit(self, item: T, member: int, urls: list[str]) -> None:
        """Answer `urls` from the cache; queue the rest within `member`'s budget,
        deferring those past it."""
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
                log.exception("link scan cache lookup of %s failed", defang(url))
                score = None
            if score is None:
                uncached.append(url)
            else:
                await self._finish(url, score, cached=True)
        granted = self.member_lookups.grant(member, len(uncached))
        if granted < len(uncached):
            uncached = await self.check_order(uncached)
            over = uncached[granted:]
            per_hour = self.member_lookups.per_hour
            log.info(
                "VirusTotal: member %s over %d new links an hour: %d link(s) of %s deferred: %s",
                member,
                per_hour,
                len(over),
                self.describe(item),
                shown_links(over),
            )
            until = self._now() + timedelta(seconds=self.member_lookups.free_in(member))
            reason = f"member {member} over {per_hour} new links an hour"
            for url in over:
                await self._defer(url, reason, until, charge_member=member)
            if self.on_over_budget is not None and self.member_lookups.first_refusal(member):
                try:
                    await self.on_over_budget(item)
                except Exception:
                    log.exception("reporting deferred links failed")
        for url in uncached[:granted]:
            await self._enqueue(member, url)
            log.info(
                "VirusTotal: queued %s (%s), %d waiting",
                defang(url),
                self.describe(item),
                len(self._pending),
            )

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
                defang(spilled[1]),
                spilled[0],
            )
            await self._defer(spilled[1], "queue full", self._now())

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
            step = await self._next_step()
            if step is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), await self._idle_seconds())
                continue
            self._busy = True
            try:
                await step
            finally:
                self._busy = False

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
        """Deferred checks not being checked in memory: the due ones oldest
        first, else all by when they are due. [] when reading fails."""
        checking = set(self._waiting)  # as of the query: it may change meanwhile
        if due:
            sql = (
                "SELECT url, charge_member, next_try_at FROM link_checks_pending "
                "WHERE next_try_at <= ? ORDER BY created_at, rowid LIMIT ?"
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

    async def _due_deferred(self) -> tuple[str, int | None] | None:
        """The oldest due deferred check: (url, member to charge)."""
        rows = await self._deferred_rows(due=True)
        return (rows[0]["url"], rows[0]["charge_member"]) if rows else None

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

    async def _retry(self, url: str, charge_member: int | None) -> None:
        """Check deferred `url` again (spending its poster's lookup first)."""
        if url in self._waiting:
            return  # checked in memory meanwhile: its verdict covers the deferred posts
        if charge_member is not None and not self.member_lookups.grant(charge_member, 1):
            per_hour = self.member_lookups.per_hour
            until = self._now() + timedelta(seconds=self.member_lookups.free_in(charge_member))
            reason = f"member {charge_member} over {per_hour} new links an hour"
            await self._defer(url, reason, until, charge_member=charge_member)
            return
        log.info("VirusTotal: retrying deferred %s", defang(url))
        self._waiting[url] = []
        await self._lookup(url)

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
            if (wait := self._capacity_wait()) is not None:
                await self._defer(url, *wait)
                return
            report = await self.client.lookup(url)
            if report is None:
                await self._done(url, None)
                return
            score = report.score
            if score is not None and self._fresh(score, report.analysed):
                await self._done(url, score)
                return
            if score is not None and self.client.budget.left_today() <= RESCAN_RESERVE:
                log.info(
                    "VirusTotal: old result kept for %s: requests left today are for new links",
                    defang(url),
                )
                await self._done(url, score)  # an old result, not the last requests
                return
            if score is not None:
                log.info("VirusTotal: rescanning %s (old result %s)", defang(url), score)
            analysis_id = await self.client.submit(url)
            if analysis_id is None:
                await self._done(url, score)
                return
            self._schedule(_Analysis(url, analysis_id, score))
        except Exception:
            log.exception("VirusTotal link check of %s failed", defang(url))
            await self._no_verdict(url)

    def _fresh(self, score: Score, analysed: datetime | None) -> bool:
        if analysed is None:
            return False
        max_age = timedelta(days=STALE_DAYS) if self.is_malicious(score) else RESCAN_AFTER
        return self._now() - analysed < max_age

    def _schedule(self, analysis: _Analysis) -> None:
        due = self._clock() + self.poll_delays[analysis.polls]
        heapq.heappush(self._polls, (due, next(self._order), analysis))

    async def _poll(self, analysis: _Analysis) -> None:
        try:
            state = await self.client.poll(analysis.analysis_id)
            if isinstance(state, Score):
                await self._done(analysis.url, state if state.engines else analysis.older)
                return
            analysis.polls += 1
            if state == "pending" and analysis.polls < len(self.poll_delays):
                self._schedule(analysis)
                return
            if state == "pending":
                log.info(
                    "VirusTotal analysis %s of %s not done after %d polls",
                    analysis.analysis_id,
                    defang(analysis.url),
                    analysis.polls,
                )
            await self._done(analysis.url, analysis.older)
        except Exception:
            log.exception("VirusTotal analysis poll for %s failed", defang(analysis.url))
            await self._no_verdict(analysis.url)

    async def _done(self, url: str, score: Score | None) -> None:
        """Store VirusTotal's answer and act on it; no answer defers the check."""
        if score is None:
            await self._no_verdict(url)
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
        log.info("VirusTotal: no verdict for %s", defang(url))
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
    ) -> None:
        """Keep the check of `url` and its posts in the database, retried from
        `until` (None: a failure, retried after RETRY_FIRST doubling with each
        one up to RETRY_MAX); given up once deferred over DEFERRED_MAX_AGE."""
        items = self._waiting.pop(url, [])
        posters = "; ".join(map(self.describe, items)) or "posted earlier"
        now = self._now()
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
                if now - created > DEFERRED_MAX_AGE:
                    earlier = await deferred_posts(self.db, url)
                    await self.db.execute("DELETE FROM link_checks_pending WHERE url = ?", (url,))
                else:
                    earlier = None
                    await self.db.execute(
                        "INSERT INTO link_checks_pending "
                        "(url, created_at, attempts, next_try_at, charge_member) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (url) DO UPDATE SET "
                        "attempts = excluded.attempts, next_try_at = excluded.next_try_at, "
                        "charge_member = excluded.charge_member",
                        (url, created.isoformat(), attempts, until.isoformat(), charge_member),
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
            log.exception("deferring the VirusTotal check of %s (%s) failed", defang(url), posters)
            return
        if earlier is not None:
            given_up = "; ".join([*map(str, earlier), *map(self.describe, items)]) or "no one"
            log.warning(
                "VirusTotal: gave up on %s (posted by %s): deferred since %s, %s",
                defang(url),
                given_up,
                created.isoformat(timespec="seconds"),
                reason,
            )
            return
        log.info(
            "VirusTotal: deferred %s (%s) until %s: %s",
            defang(url),
            posters,
            until.isoformat(timespec="seconds"),
            reason,
        )

    async def _take_deferred(self, url: str) -> list[PostedLink]:
        """The deferred posts of `url`, its deferred check done (removed)."""
        try:
            async with self.db.transaction():
                posts = await deferred_posts(self.db, url)
                await self.db.execute("DELETE FROM link_checks_pending WHERE url = ?", (url,))
        except Exception:
            log.exception("reading the deferred posts of %s failed", defang(url))
            return []
        return posts

    async def _finish(self, url: str, score: Score, *, cached: bool = False) -> None:
        items = self._waiting.pop(url, [])
        posts = await self._take_deferred(url)
        source = " (cached)" if cached else ""
        deferred = f", and {len(posts)} deferred post(s)" if posts else ""
        if not self.is_malicious(score):
            log.info("VirusTotal clean %s: %s%s%s", score, defang(url), source, deferred)
            return
        posters = "; ".join([*map(self.describe, items), *map(str, posts)])
        log.info(
            "VirusTotal flagged %s >= %d: %s posted by %s%s",
            score,
            self.threshold,
            defang(url),
            posters or "no one still waiting",
            source,
        )
        if not items and not posts:
            return
        try:
            await self.on_flagged(url, score, items, posts)
        except Exception:
            log.exception("acting on the flagged link %s failed", defang(url))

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


async def deferred_posts(db: Database, url: str) -> list[PostedLink]:
    """The posts of `url`'s deferred check, oldest first."""
    rows = await db.fetchall(
        "SELECT guild_id, channel_id, message_id, author_id, posted_at, staff "
        "FROM link_check_posts WHERE url = ? ORDER BY posted_at, message_id",
        (url,),
    )
    return [
        PostedLink(
            r["guild_id"],
            r["channel_id"],
            r["message_id"],
            r["author_id"],
            datetime.fromisoformat(r["posted_at"]),
            bool(r["staff"]),
        )
        for r in rows
    ]


def build_link_scanner[T](
    config: VirusTotalConfig,
    db: Database,
    on_flagged: Callable[[str, Score, list[T], list[PostedLink]], Awaitable[None]],
    *,
    post_of: Callable[[T], PostedLink],
    on_over_budget: Callable[[T], Awaitable[None]] | None = None,
    on_quota_spent: Callable[[SpentQuota], None] | None = None,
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
        VirusTotalClient(config.api_key, budget),
        on_flagged,
        post_of=post_of,
        threshold=config.threshold,
        clean_days=config.clean_cache_days,
        min_malicious=config.min_malicious,
        member_lookups_per_hour=config.member_lookups_per_hour,
        on_over_budget=on_over_budget,
        skip_domains=config.skip_domains,
        describe=describe,
        link_bans=link_bans,
    )
