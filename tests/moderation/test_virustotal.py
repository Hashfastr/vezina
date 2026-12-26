"""VirusTotal link checks: score maths, skipped sites, the request budget, the
client (httpx.MockTransport), the cache and the background scanner."""

import asyncio
import base64
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest

from vezina.config import VirusTotalConfig
from vezina.moderation import virustotal as vt
from vezina.moderation.detectors import MessageInfo, Severity, UserHistory
from vezina.moderation.linkbans import BannedLinkDetector, LinkBans
from vezina.moderation.unmask import extract_urls
from vezina.moderation.virustotal import (
    LinkScanner,
    PostedLink,
    RequestBudget,
    Score,
    SpentQuota,
    UncheckedLinks,
    UrlReport,
    VirusTotalClient,
    cached_score,
    host_checked,
    is_skipped,
    store_score,
    url_id,
)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
BAD = Score(malicious=25, suspicious=6, harmless=50, undetected=13)  # 31/94
CLEAN = Score(harmless=70, undetected=24)
URL = "https://evil.example/login"


# --- score maths -------------------------------------------------------------


def test_score_counts_engines_with_a_verdict_only():
    stats = {"malicious": 25, "suspicious": 6, "harmless": 50, "undetected": 13, "timeout": 9}
    score = Score.from_stats(stats | {"type-unsupported": 3})
    assert score == BAD and score.flagged == 31 and score.engines == 94
    assert str(score) == "31/94"
    assert Score.from_stats({"malicious": "x", "harmless": True, "undetected": -1}) == Score()


@pytest.mark.parametrize(
    ("score", "malicious"),
    [
        (Score(malicious=10, harmless=84), True),  # 10/94: exactly the threshold
        (Score(malicious=9, harmless=85), False),
        (Score(malicious=4, suspicious=6, undetected=84), True),  # suspicious counts
        (Score(malicious=10), True),  # a count, not a share of the engines
        (Score(), False),  # no engine answered: no verdict
        (BAD, True),
        (CLEAN, False),
    ],
)
def test_threshold(score, malicious):
    assert score.is_malicious(10) is malicious


def test_min_malicious_tightens_the_threshold():
    score = Score(malicious=4, suspicious=26, harmless=70)  # 30 flag it
    assert score.is_malicious(10) and score.is_malicious(10, min_malicious=4)
    assert not score.is_malicious(10, min_malicious=5)  # suspicious ones don't count


def test_url_id_is_unpadded_base64url():
    url = "https://a.example/?q=1"
    assert "=" not in url_id(url)
    assert base64.urlsafe_b64decode(url_id(url) + "==") == url.encode()


# --- skipped sites -----------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://discord.com/channels/1/2",
        "https://cdn.discordapp.com/attachments/1/x.png",
        "https://media.discordapp.net/x.gif",
        "https://www.youtube.com/watch?v=x",
        "https://youtu.be/x",
        "https://en.wikipedia.org/wiki/Hockey",
        "https://www.nhl.com/oilers",
        "https://old.reddit.com/r/hockey",
        "https://fxtwitter.com/a/status/1",
        "https://fixupx.com/a/status/1",
        "https://kkinstagram.com/p/x",
        "https://bskx.app/profile/a/post/b",
        "https://vm.tnktok.com/x",
        "https://tenor.com/view/x",
        "https://bsky.app/profile/a",
        "https://www.tsn.ca/nhl/x",
        "https://records.nhl.com/x",
        "https://i.imgur.com/x.png",
        "https://www.thepwhl.com/en/stats",
        "https://www.bbc.co.uk/sport/x",
        "https://www.dailyfaceoff.com/teams/x",
        "not a url",
    ],
)
def test_common_sites_are_skipped(url):
    assert is_skipped(url)


@pytest.mark.parametrize(
    "url", ["https://evil.example/", "https://notdiscord.com/x", "https://discord.com.evil.io/"]
)
def test_other_sites_are_checked(url):
    assert not is_skipped(url)


def test_configured_skip_domains():
    assert is_skipped("https://www.hfboards.com/x", ["hfboards.com"])
    assert not is_skipped("https://www.hfboards.com/x")


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://www.google.com/search?q=hockey", True),
        ("https://google.com/", True),
        ("https://maps.google.com/x", True),
        ("https://news.google.com/x", True),
        # anyone's pages and files: looked up
        ("https://docs.google.com/forms/d/x/viewform", False),
        ("https://sites.google.com/view/free-nitro", False),
        ("https://drive.google.com/file/d/x/view", False),
        ("https://forms.google.com/x", False),
        ("https://evil.www.google.com.example/", False),
    ],
)
def test_only_google_s_own_pages_are_skipped(url, skipped):
    assert is_skipped(url) is skipped


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://www.tumblr.com/dashboard", True),
        ("https://tumblr.com/", True),
        # a blog is its owner's HTML and scripts: looked up
        ("https://claim-nitro.tumblr.com/", False),
        ("https://www.claim-nitro.tumblr.com/", False),
    ],
)
def test_only_tumblr_s_own_pages_are_skipped(url, skipped):
    assert is_skipped(url) is skipped


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://discord.com/channels/1/2", True),
        ("https://discord.gg/nhl", True),
        ("https://discordapp.com/invite/nhl", True),
        ("https://www.discordapp.com/channels/1/2", True),
        # images, videos, emojis and avatars on the CDN: skipped
        ("https://cdn.discordapp.com/attachments/1/2/goal.mp4", True),
        ("https://media.discordapp.net/attachments/1/2/a.webp?width=400", True),
        ("https://cdn.discordapp.com/emojis/1.gif?size=48", True),
        ("https://images-ext-1.discordapp.net/external/x/https/a.example/b.jpg", True),
        ("https://cdn.discordapp.com/attachments/1/2/", True),
        # anyone's programs, archives, documents and web pages: looked up
        ("https://cdn.discordapp.com/attachments/1/2/setup.exe", False),
        ("https://cdn.discordapp.com/attachments/1/2/Game.Patch.zip", False),
        ("https://media.discordapp.net/attachments/1/2/free-nitro.html", False),
        ("https://cdn.discordapp.com/attachments/1/2/invoice.pdf", False),
        ("https://cdn.discordapp.com/attachments/1/2/report.docm", False),
        ("https://cdn.discordapp.com/attachments/1/2/run.js", False),
        ("https://cdn.discordapp.com/attachments/1/2/app.apk", False),
        ("https://cdn.discordapp.com/attachments/1/2/payload", False),  # no extension
        ("https://cdn.discordapp.com/attachments/1/2/setup%252Eexe", False),
    ],
)
def test_discord_s_pages_are_skipped_but_not_risky_cdn_files(url, skipped):
    assert is_skipped(url) is skipped


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://github.com/", True),
        ("https://github.com/Rapptz/discord.py", True),
        ("https://github.com/Rapptz/discord.py/issues/1", True),
        ("https://github.com/Rapptz/discord.py/blob/master/README.rst", True),
        ("https://www.github.com/Rapptz/discord.py/releases", True),
        # files anyone uploads: looked up
        ("https://github.com/a/b/releases/download/v1/setup.exe", False),
        ("https://github.com/a/b/releases/latest/download/invoice.pdf", False),
        ("https://github.com/a/b/releases/latest", True),  # the release's page
        ("https://github.com/a/b/raw/main/x.ps1", False),
        ("https://github.com/a/b/blob/main/x.ps1?raw=true", False),
        ("https://github.com/a/b/archive/refs/heads/main.zip", False),
        ("https://github.com/a/b/files/123/patch.zip", False),
        ("https://github.com/user-attachments/files/123/patch.zip", False),
        ("https://raw.githubusercontent.com/a/b/main/x.ps1", False),
        ("https://objects.githubusercontent.com/github-production-release-asset/x", False),
        ("https://gist.github.com/a/123", False),
        ("https://codeload.github.com/a/b/zip/refs/heads/main", False),
    ],
)
def test_only_github_s_pages_are_skipped_not_its_files(url, skipped):
    assert is_skipped(url) is skipped


def test_configured_skip_domains_win_over_the_file_rules():
    url = "https://github.com/a/b/releases/download/v1/setup.exe"
    assert is_skipped(url, ["github.com"])
    assert is_skipped("https://cdn.discordapp.com/attachments/1/2/a.exe", ["discordapp.com"])


@pytest.mark.parametrize(
    ("url", "nested"),
    [
        ("https://www.google.com/url?q=https://evil.example/x&sa=D", ["https://evil.example/x"]),
        ("https://www.google.com/url?q=https%3A%2F%2Fevil.example%2Fx", ["https://evil.example/x"]),
        (
            "https://l.facebook.com/l.php?u=https%253A%252F%252Fevil.example",
            ["https://evil.example/"],
        ),
        (
            "https://www.youtube.com/redirect?q=https%3A%2F%2Fevil.example%2Fdl&v=1",
            ["https://evil.example/dl"],
        ),
        # in the path, with the query
        (
            "https://web.archive.org/web/2020/https://evil.example/a?b=1",
            ["https://evil.example/a?b=1"],
        ),
        ("https://r.example/go/https%3A%2F%2Fevil.example%2Fp", ["https://evil.example/p"]),
        # a redirect to a redirect
        (
            "https://r.example/?a=https://r2.example/?b=https%3A%2F%2Fevil.example%2F",
            [
                "https://r2.example/?b=https://evil.example/",
                "https://evil.example/",
            ],
        ),
        ("https://evil.example/plain?x=1&y=evil.example", []),
        # a known redirect's destination without a scheme
        ("https://www.google.com/url?q=evil.example/login", ["https://evil.example/login"]),
        ("https://www.google.com/amp/s/evil.example/login", ["https://evil.example/login"]),
        (
            "https://www.google.com/amp/s/evil.example/a?b=1",
            ["https://evil.example/a?b=1"],
        ),
        ("https://www.youtube.com/redirect?q=evil.example%2Fdl", ["https://evil.example/dl"]),
        ("https://l.facebook.com/l.php?u=evil.example%252Fx", ["https://evil.example/x"]),
        ("https://r.example/?url=www.evil.example", ["https://www.evil.example/"]),
        # read as extract_urls reads text: a bare host isn't a link
        ("https://r.example/?url=evil.example", []),
        # q is a search anywhere but on a redirect page; other parameters aren't read
        ("https://www.google.com/search?q=evil.example/login", []),
        ("https://r.example/?to=evil.example/login", []),
        ("https://r.example/?u=12345", []),
        ("https://r.example/?u=evil.example%20www.other.example", []),
        ("https://www.google.com/amp/evil.example/x", []),  # only /amp/s/ (https)
        (
            "https://evil.example/?self=https://evil.example/?self=x",
            ["https://evil.example/?self=x"],
        ),
    ],
)
def test_nested_urls_finds_redirect_destinations(url, nested):
    assert vt.nested_urls(url) == nested


def test_nested_urls_are_capped():
    many = "&".join(f"u{i}=https://e{i}.example/" for i in range(20))
    assert len(vt.nested_urls(f"https://r.example/?{many}")) == vt.NESTED_MAX
    deep = "https://evil.example/"
    for _ in range(vt.NESTED_DEPTH + 2):
        deep = f"https://r.example/?u={deep.replace('%', '%25').replace(':', '%3A')}"
    assert len(vt.nested_urls(deep)) == vt.NESTED_DEPTH


def _wrapped(url: str, times: int) -> str:
    for _ in range(times):
        url = f"https://www.google.com/url?q={quote(url, safe='')}"
    return url


def test_repeated_decoys_count_once_so_they_cant_hide_the_destination():
    decoys = "&".join(["a=https://x.com/1"] * (vt.NESTED_MAX + 1))
    url = f"https://www.google.com/url?{decoys}&q=https://evil.example/login"
    assert "https://evil.example/login" in vt.nested_urls(url)
    assert not vt.nests_too_many(url)


def test_a_destination_nested_past_the_depth_is_too_many():
    assert vt.nested_urls(_wrapped("https://evil.example/login", vt.NESTED_DEPTH))[-1] == (
        "https://evil.example/login"
    )
    assert not vt.nests_too_many(_wrapped("https://evil.example/login", vt.NESTED_DEPTH))
    deeper = _wrapped("https://evil.example/login", vt.NESTED_DEPTH + 1)
    assert "https://evil.example/login" not in vt.nested_urls(deeper)
    assert vt.nests_too_many(deeper)


def test_nests_too_many_tells_when_nested_urls_stops_short():
    """Decoys before a redirect's real destination: nested_urls reads only
    NESTED_MAX, so the moderation detectors delete such a link (too_many_links)."""
    decoys = "&".join(f"u{i}=https://x.com/{i}" for i in range(vt.NESTED_MAX))
    assert not vt.nests_too_many(f"https://www.google.com/url?{decoys}")
    hidden = f"https://www.google.com/url?{decoys}&q=https://evil.example/login"
    assert "https://evil.example/login" not in vt.nested_urls(hidden)
    assert vt.nests_too_many(hidden)
    assert not vt.nests_too_many("https://www.google.com/url?q=https://evil.example/login")


def test_with_nested_urls_keeps_order_and_dedupes():
    redirect = "https://www.google.com/url?q=https://evil.example/x"
    urls = [redirect, "https://evil.example/x", "https://ok.example/"]
    assert vt.with_nested_urls(urls) == [redirect, "https://evil.example/x", "https://ok.example/"]


# --- request budget ----------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.day = date(2026, 12, 23)
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def budget(
    clock: Clock,
    per_minute: int = 4,
    per_day: int = 500,
    on_spent=None,
    per_month: int = 15_500,
    db=None,
) -> RequestBudget:
    return RequestBudget(
        per_minute,
        per_day,
        per_month,
        db=db,
        on_spent=on_spent,
        clock=clock,
        today=lambda: clock.day,
        sleep=clock.sleep,
    )


async def test_budget_spreads_requests_over_the_minute():
    clock = Clock()
    spend = budget(clock, per_minute=2)
    assert await spend.take() and await spend.take()
    assert clock.slept == []
    assert await spend.take()
    assert clock.slept == [pytest.approx(30.0)]  # one token every 30 s


async def test_budget_daily_quota_skips_until_the_next_utc_day(caplog):
    clock = Clock()
    spent: list[SpentQuota] = []
    spend = budget(clock, per_day=2, on_spent=spent.append)
    assert await spend.take() and spend.left_today() == 1
    assert await spend.take()
    assert not await spend.take() and not await spend.take()
    assert clock.slept == []  # skipped, not waited for
    # told once (the #mod-log note), and logged
    assert spent == [SpentQuota("daily", 2, date(2026, 12, 24))]
    assert "daily quota (2) spent until 2026-12-24" in caplog.text
    clock.day += timedelta(days=1)
    assert spend.left_today() == 2
    assert await spend.take()


async def test_budget_monthly_quota_skips_until_the_next_utc_month(caplog):
    clock = Clock()  # 2026-12-23
    spent: list[SpentQuota] = []
    spend = budget(clock, per_day=2, per_month=3, on_spent=spent.append)
    assert await spend.take() and await spend.take()
    clock.day += timedelta(days=1)
    assert spend.left_today() == 1  # the month's last request
    assert await spend.take()
    assert not await spend.take()
    clock.day += timedelta(days=1)
    assert spend.left_today() == 0 and not await spend.take()  # a new day, same month
    assert [s.period for s in spent] == ["daily", "monthly"]
    assert spent[-1] == SpentQuota("monthly", 3, date(2027, 1, 1))
    assert "monthly quota (3) spent until 2027-01-01" in caplog.text
    clock.day = date(2027, 1, 1)
    assert spend.left_today() == 2
    assert await spend.take()


async def test_budget_counts_survive_a_restart(db):
    clock = Clock()
    first = budget(clock, per_day=3, per_month=10, db=db)
    assert await first.take() and await first.take()
    restarted = budget(clock, per_day=3, per_month=10, db=db)
    assert await restarted.take()
    assert not await restarted.take()  # the day's 3 were spent across the restart
    clock.day += timedelta(days=1)
    tomorrow = budget(clock, per_day=3, per_month=10, db=db)
    assert await tomorrow.take()
    assert tomorrow.left_today() == 2  # a new day; the month still counts 4 of 10
    later = budget(clock, per_day=100, per_month=5, db=db)
    assert await later.take()
    assert not await later.take()  # the month's 5 were spent across restarts
    clock.day = date(2027, 1, 1)
    next_month = budget(clock, per_day=100, per_month=5, db=db)
    assert await next_month.take() and next_month.left_today() == 4


async def test_budget_ignores_unreadable_stored_counts(db):
    await db.kv_set(vt.QUOTA_KV_KEY, "not json")
    spend = budget(Clock(), per_day=2, db=db)
    assert await spend.take() and spend.left_today() == 1


async def test_budget_backs_off_after_429_doubling():
    clock = Clock()
    spend = budget(clock)
    assert spend.rate_limited() == 60
    assert spend.rate_limited() == 120
    assert await spend.take()
    assert sum(clock.slept) >= 120
    spend.succeeded()
    assert spend.rate_limited() == 60
    for _ in range(20):
        spend.rate_limited()
    assert spend.rate_limited() == vt.MAX_BACKOFF_SECONDS


# --- client ------------------------------------------------------------------


def analysis(stats: Score, status: str = "completed") -> dict[str, Any]:
    counts = {
        "malicious": stats.malicious,
        "suspicious": stats.suspicious,
        "harmless": stats.harmless,
        "undetected": stats.undetected,
        "timeout": 2,
    }
    return {"data": {"id": "an-1", "attributes": {"status": status, "stats": counts}}}


def url_report(stats: Score, analysed: datetime = NOW) -> dict[str, Any]:
    counts = {
        "malicious": stats.malicious,
        "suspicious": stats.suspicious,
        "harmless": stats.harmless,
        "undetected": stats.undetected,
    }
    attributes = {
        "last_analysis_stats": counts,
        "last_analysis_date": int(analysed.timestamp()),
    }
    return {"data": {"id": "u", "attributes": attributes}}


def client(
    handler, clock: Clock | None = None, per_day: int = 500, **kwargs: Any
) -> VirusTotalClient:
    clock = clock or Clock()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VirusTotalClient(
        "secret", budget(clock, per_minute=100, per_day=per_day), http, **kwargs
    )


async def test_lookup_known_url_is_one_request():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=url_report(BAD))

    assert await client(handler).lookup(URL) == UrlReport(BAD, NOW)
    (request,) = seen
    assert request.method == "GET"
    assert request.url.path == f"/api/v3/urls/{url_id(URL)}"
    assert request.headers["x-apikey"] == "secret"


async def test_lookup_unknown_url():
    assert await client(lambda r: httpx.Response(404)).lookup(URL) == UrlReport(None)
    no_engines = url_report(Score())
    assert await client(lambda r: httpx.Response(200, json=no_engines)).lookup(URL) == UrlReport(
        None, NOW
    )


async def test_submit_and_poll():
    polls = iter([analysis(BAD, "queued"), analysis(BAD)])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/api/v3/urls"
            assert request.content == b"url=https%3A%2F%2Fevil.example%2Flogin"
            return httpx.Response(200, json={"data": {"type": "analysis", "id": "an-1"}})
        assert request.url.path == "/api/v3/analyses/an-1"
        return httpx.Response(200, json=next(polls))

    vt_client = client(handler)
    assert await vt_client.submit(URL) == "an-1"
    assert await vt_client.poll("an-1") == "pending"
    assert await vt_client.poll("an-1") == BAD
    assert await client(lambda r: httpx.Response(500)).poll("an-1") == "failed"
    assert await client(lambda r: httpx.Response(200, text="x")).submit(URL) is None


async def test_429_backs_off_and_gives_no_verdict():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"code": "QuotaExceededError"}})

    clock = Clock()
    vt_client = client(handler, clock)
    assert await vt_client.lookup(URL) is None
    assert await vt_client.poll("an-1") == "pending"  # retried at the next poll
    assert sum(clock.slept) >= vt.MIN_BACKOFF_SECONDS  # the second waited out the pause


async def test_spent_quota_skips_without_a_request():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=url_report(CLEAN))

    vt_client = client(handler, per_day=1)
    assert await vt_client.lookup(URL) == UrlReport(CLEAN, NOW)
    assert await vt_client.lookup("https://other.example/") is None
    assert len(seen) == 1


async def test_network_errors_and_odd_answers_are_no_verdict():
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert await client(broken).lookup(URL) is None
    assert await client(lambda r: httpx.Response(500)).lookup(URL) is None
    assert await client(lambda r: httpx.Response(200, text="not json")).lookup(URL) == UrlReport(
        None
    )


async def test_client_logs_each_request_defanged_and_never_the_key(caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"data": {"type": "analysis", "id": "an-1"}})
        if request.url.path.startswith("/api/v3/analyses/"):
            return httpx.Response(200, json=analysis(BAD))
        return httpx.Response(200, json=url_report(BAD))

    vt_client = client(handler)
    await vt_client.lookup(URL)
    await vt_client.submit(URL)
    await vt_client.poll("an-1")
    await client(lambda r: httpx.Response(404)).lookup(URL)
    assert caplog.messages == [
        "VirusTotal lookup of https://evil[.]example/login: known, 31/94 engines flag it "
        "(analysed 2026-12-23T12:00:00+00:00)",
        "VirusTotal submitted https://evil[.]example/login: analysis an-1",
        "VirusTotal poll of analysis an-1: completed, 31/94 engines flag it",
        "VirusTotal lookup of https://evil[.]example/login: unknown (404)",
    ]
    assert "secret" not in caplog.text


async def test_refused_api_key_is_warned_about_once(caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    vt_client = client(lambda r: httpx.Response(401, json={"error": {"code": "WrongCredentials"}}))
    assert await vt_client.lookup(URL) is None
    assert await vt_client.lookup(URL) is None
    refused = [m for m in caplog.messages if "refused the API key" in m]
    assert refused == [
        "VirusTotal refused the API key (HTTP 401): link checks fail until it is fixed"
    ]
    assert "secret" not in caplog.text


async def test_a_key_refused_while_running_is_told_once_until_it_works_again():
    statuses = iter([200, 403, 403, 200, 401])
    told: list[int] = []
    vt_client = client(lambda r: httpx.Response(next(statuses), json={}), on_refused=told.append)
    for _ in range(5):
        await vt_client.lookup(URL)
    assert told == [403, 401]  # revoked after a first good answer, then again


# --- cache -------------------------------------------------------------------


async def test_cache_keeps_clean_results_for_a_while_and_malicious_ones_for_good(db):
    keep = {"threshold": 10, "clean_days": 7}
    await store_score(db, "https://clean.example/", CLEAN, now=NOW, **keep)
    await store_score(db, URL, BAD, now=NOW, **keep)
    soon, later = NOW + timedelta(days=6), NOW + timedelta(days=8)
    assert await cached_score(db, "https://clean.example/", now=soon, **keep) == CLEAN
    assert await cached_score(db, "https://clean.example/", now=later, **keep) is None
    assert await cached_score(db, URL, now=NOW + timedelta(days=400), **keep) == BAD
    assert await cached_score(db, "https://never.example/", now=NOW, **keep) is None
    # storing prunes expired clean results, never malicious ones
    await store_score(db, "https://new.example/", CLEAN, now=later, **keep)
    rows = await db.fetchall("SELECT url FROM link_scans ORDER BY url")
    assert [r["url"] for r in rows] == [URL, "https://new.example/"]


async def test_cache_pruning_agrees_with_is_malicious(db):
    edge = Score(malicious=3, suspicious=7)  # exactly 10: malicious in Python and SQL
    keep = {"threshold": 10, "clean_days": 1, "min_malicious": 3}
    await store_score(db, "https://edge.example/", edge, now=NOW, **keep)
    await store_score(db, "https://few.example/", Score(2, 8, 0, 0), now=NOW, **keep)
    later = NOW + timedelta(days=2)
    await store_score(db, "https://new.example/", CLEAN, now=later, **keep)
    rows = await db.fetchall("SELECT url FROM link_scans ORDER BY url")
    # few.example: 10/10 flag it but only 2 say malicious (min_malicious 3): clean
    assert [r["url"] for r in rows] == ["https://edge.example/", "https://new.example/"]
    assert await cached_score(db, "https://edge.example/", now=later, **keep) == edge


async def test_host_checked(db):
    await store_score(db, URL, CLEAN, now=NOW, threshold=10, clean_days=1)
    assert await host_checked(db, "evil.example")
    assert not await host_checked(db, "evil.exampl")
    assert not await host_checked(db, "other.example")


# --- scanner -----------------------------------------------------------------


class FakeBudget:
    """`spent`: the quota is spent until then; `pause`: seconds of a 429's pause."""

    def __init__(self, left: int = 500) -> None:
        self.left = left
        self.spent: datetime | None = None
        self.pause = 0.0

    def left_today(self) -> int:
        return self.left

    def spent_until(self) -> datetime | None:
        return self.spent

    def paused_for(self) -> float:
        return self.pause


class FakeClient:
    """VirusTotal: `reports` by URL (missing: unknown, 404), analyses complete
    with `scores` after `pending_polls` polls. `calls` records every request."""

    def __init__(
        self,
        scores: dict[str, Score | None] | None = None,
        reports: dict[str, UrlReport] | None = None,
        pending_polls: int = 0,
    ) -> None:
        self.scores = scores or {}
        self.reports = reports or {}
        self.pending_polls = pending_polls
        self.budget = FakeBudget()
        self.calls: list[str] = []
        self.gate: Any = None  # an asyncio.Event lookups wait for, when set
        self.closed = False
        self._polled: dict[str, int] = {}

    @property
    def checked(self) -> list[str]:
        return [c.split(" ", 1)[1] for c in self.calls if c.startswith("lookup ")]

    async def lookup(self, url: str) -> UrlReport | None:
        self.calls.append(f"lookup {url}")
        if self.gate is not None:
            await self.gate.wait()
        if url == "https://boom.example/":
            raise RuntimeError("boom")
        if url in self.reports:
            return self.reports[url]
        if url in self.scores:  # known to VirusTotal, analysed just now
            score = self.scores[url]
            return None if score is None else UrlReport(score, NOW)
        return UrlReport(None)

    async def submit(self, url: str) -> str | None:
        self.calls.append(f"submit {url}")
        return f"an:{url}"

    async def poll(self, analysis_id: str) -> Any:
        self.calls.append(f"poll {analysis_id}")
        url = analysis_id.removeprefix("an:")
        self._polled[url] = self._polled.get(url, 0) + 1
        if self._polled[url] <= self.pending_polls:
            return "pending"
        return self.scores.get(url) or Score()

    async def close(self) -> None:
        self.closed = True


Flagged = list[tuple[str, Score, list[str]]]


def post_of(item: str) -> PostedLink:
    """Item "m7" is message 7 in channel 10 of guild 1, by member 70."""
    message_id = int(item.removeprefix("m"))
    return PostedLink(1, 10, message_id, 70, NOW, staff=item == "m99")


class Over(list[str]):
    """The items `on_over_budget` reported, in order; `links`: what it said
    of each. `given_up`: each call of `on_given_up` (posts as "m<id>" by
    link, why)."""

    def __init__(self) -> None:
        super().__init__()
        self.links: dict[str, UncheckedLinks] = {}
        self.given_up: list[tuple[dict[str, list[str]], str]] = []


def scanner(db, fake: FakeClient, **kwargs: Any) -> tuple[LinkScanner[str], Flagged, Over]:
    """The scanner, what it flagged (deferred posts as "m<id>" after the
    items) and the items over their member's budget."""
    flagged: Flagged = []
    over = Over()

    async def on_flagged(url: str, score: Score, items: list[str], posts: list[PostedLink]) -> None:
        flagged.append((url, score, [*items, *(f"m{p.message_id}" for p in posts)]))

    async def on_over_budget(item: str, unchecked: UncheckedLinks) -> None:
        over.append(item)
        over.links[item] = unchecked

    def on_given_up(posts: dict[str, list[PostedLink]], why: str) -> None:
        by_link = {url: [f"m{p.message_id}" for p in found] for url, found in posts.items()}
        over.given_up.append((by_link, why))

    vt_client: Any = fake
    options: dict[str, Any] = {
        "threshold": 10,
        "clean_days": 1,
        "poll_delays": (0.0, 0.001, 0.001),
        "on_over_budget": on_over_budget,
        "on_given_up": on_given_up,
        "post_of": post_of,
        "now": lambda: NOW,
    }
    return LinkScanner(db, vt_client, on_flagged, **(options | kwargs)), flagged, over


async def test_scanner_logs_queued_skipped_and_verdicts(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    scan, _, _ = scanner(db, FakeClient({URL: BAD, "https://ok.example/": CLEAN}))
    scan.submit("m1", [URL, "https://ok.example/", "https://www.nhl.com/"], member=1)
    scan.submit("m2", [URL], member=2)
    await scan.wait_idle()
    scan.submit("m3", [URL], member=3)  # answered by the cache
    await scan.wait_idle()
    for line in (
        "VirusTotal: not checking https://www[.]nhl[.]com/ (m1): skip-listed domain",
        "VirusTotal: https://evil[.]example/login (m2) already being checked: joins that check",
        "VirusTotal: queued https://evil[.]example/login (m1), 1 waiting",
        "VirusTotal flagged 31/94 >= 10: https://evil[.]example/login posted by m1; m2",
        "VirusTotal clean 0/94: https://ok[.]example/",
        "VirusTotal flagged 31/94 >= 10: https://evil[.]example/login posted by m3 (cached)",
    ):
        assert line in caplog.messages
    assert "evil.example" not in caplog.text


async def test_scanner_skips_banned_links(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    bans = LinkBans()
    await bans.add(db, URL, source="moderator")
    fake = FakeClient({URL: BAD, "https://ok.example/": CLEAN})
    scan, flagged, _ = scanner(db, fake, link_bans=lambda: bans)
    links = [URL, "https://www.evil.example/other", "https://ok.example/"]
    scan.submit("m1", links, member=1)
    await scan.wait_idle()
    assert fake.checked == ["https://ok.example/"] and flagged == []
    line = (
        "VirusTotal: not checking https://evil[.]example/login (m1): "
        "already banned (evil[.]example (whole site), moderator)"
    )
    assert line in caplog.messages


async def test_scanner_dedupes_a_link_posted_many_times(db):
    fake = FakeClient({URL: BAD})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [URL], member=1)
    scan.submit("m2", [URL, URL], member=2)
    await scan.wait_idle()
    assert fake.checked == [URL]
    assert flagged == [(URL, BAD, ["m1", "m2"])]
    # later posts are answered from the cache
    scan.submit("m3", [URL], member=3)
    await scan.wait_idle()
    assert fake.checked == [URL]
    assert flagged[-1] == (URL, BAD, ["m3"])


async def test_scanner_clean_skipped_and_failing_links(db):
    fake = FakeClient({"https://clean.example/": CLEAN})
    scan, flagged, _ = scanner(db, fake)
    links = ["https://discord.com/x", "https://clean.example/", "https://boom.example/"]
    scan.submit("m1", links, member=1)
    await scan.wait_idle()
    assert sorted(fake.checked) == ["https://boom.example/", "https://clean.example/"]
    assert flagged == []
    scan.submit("m2", ["https://boom.example/"], member=1)  # a failure isn't stuck "in flight"
    await scan.wait_idle()
    assert fake.checked.count("https://boom.example/") == 2
    await scan.close()
    assert fake.closed


async def test_scanner_unknown_url_is_submitted_and_polled_without_blocking(db):
    other = "https://other.example/"
    fake = FakeClient({URL: BAD}, reports={URL: UrlReport(None)}, pending_polls=1)
    scan, flagged, _ = scanner(db, fake, poll_delays=(0.1, 0.1))
    scan.submit("m1", [URL], member=1)
    await asyncio.sleep(0.01)  # URL's analysis is waiting for its first poll
    scan.submit("m2", [other], member=2)
    await scan.wait_idle()
    assert fake.calls == [
        f"lookup {URL}",
        f"submit {URL}",
        f"lookup {other}",  # not stuck behind URL's analysis
        f"submit {other}",
        f"poll an:{URL}",
        f"poll an:{other}",
        f"poll an:{URL}",
        f"poll an:{other}",
    ]
    assert flagged == [(URL, BAD, ["m1"])]


async def test_scanner_analysis_never_done_keeps_an_older_clean_result(db):
    stale = NOW - timedelta(days=2)
    fake = FakeClient(reports={URL: UrlReport(CLEAN, stale)}, pending_polls=99)
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert fake.calls.count(f"poll an:{URL}") == 3  # one per poll delay
    assert flagged == [] and await pending_urls(db) == []
    assert await cached_score(db, URL, threshold=10, clean_days=1, now=NOW) == CLEAN


class FailingSubmitClient(FakeClient):
    async def submit(self, url: str) -> str | None:
        self.calls.append(f"submit {url}")
        return None


@pytest.mark.parametrize("failure", ["never done", "submit fails", "no engines"])
async def test_scanner_rescanning_flagged_never_acts_on_an_old_flagging_result(db, failure):
    """rescan_flagged_after_days set: an older flagging result is redone,
    and it is no fallback when the new analysis fails."""
    stale = NOW - timedelta(days=31)
    reports = {URL: UrlReport(BAD, stale)}
    if failure == "submit fails":
        fake: FakeClient = FailingSubmitClient(reports=reports)
    else:
        fake = FakeClient(reports=reports, pending_polls=99 if failure == "never done" else 0)
    scan, flagged, _ = scanner(db, fake, rescan_flagged_after_days=30)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert f"submit {URL}" in fake.calls
    # the site may be clean by now: no verdict, retried later, nothing stored
    assert flagged == [] and await pending_urls(db) == [URL]
    assert await cached_score(db, URL, threshold=10, clean_days=1, now=NOW) is None


async def test_scanner_rescans_an_old_flagging_result_with_the_last_requests(db):
    stale = NOW - timedelta(days=31)
    fake = FakeClient({URL: CLEAN}, reports={URL: UrlReport(BAD, stale)})
    fake.budget.left = vt.RESCAN_RESERVE
    scan, flagged, _ = scanner(db, fake, rescan_flagged_after_days=30)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert f"submit {URL}" in fake.calls and flagged == []


@pytest.mark.parametrize(
    ("age", "left", "rescanned"),
    [
        (timedelta(hours=2), 500, False),  # a fresh clean result
        (timedelta(days=2), 500, True),  # an old clean result: rescanned
        (timedelta(days=2), vt.RESCAN_RESERVE, False),  # but not with the last requests
        (timedelta(days=20), 500, False),  # a flagging one is acted on as is
    ],
)
async def test_scanner_rescans_old_clean_results(db, age, left, rescanned):
    old = CLEAN if age < timedelta(days=10) else BAD
    fake = FakeClient({URL: BAD}, reports={URL: UrlReport(old, NOW - age)})
    fake.budget.left = left
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert (f"submit {URL}" in fake.calls) is rescanned
    assert bool(flagged) is (rescanned or old == BAD)


async def test_scanner_answers_every_link_from_the_cache(db):
    decoys = [f"https://decoy{i}.example/" for i in range(8)]
    for decoy in decoys:
        await store_score(db, decoy, CLEAN, now=NOW, threshold=10, clean_days=1)
    fake = FakeClient({URL: BAD})
    scan, flagged, over = scanner(db, fake, member_lookups_per_hour=1)
    scan.submit("m1", [*decoys, URL], member=1)  # the real link after 8 decoys
    await scan.wait_idle()
    assert fake.checked == [URL]  # the cache answered the decoys
    assert flagged == [(URL, BAD, ["m1"])] and over == []


async def test_scanner_skip_listed_decoys_cannot_hide_a_link(db):
    decoys = " ".join(f"https://www.nhl.com/news/{i}" for i in range(20))
    fake = FakeClient({URL: BAD})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", extract_urls(f"{decoys} {URL}"), member=1)
    await scan.wait_idle()
    assert fake.checked == [URL]
    assert flagged == [(URL, BAD, ["m1"])]


async def test_scanner_member_budget_checks_the_most_telling_links(db):
    await store_score(db, "https://seen.example/old", CLEAN, now=NOW, threshold=10, clean_days=1)
    decoys = [f"https://pad.example/{i}" for i in range(6)]
    seen = [f"https://seen.example/{i}" for i in range(3)]
    links = [*decoys, *seen, "https://a.example/", URL, "https://pad.example/last"]
    fake = FakeClient({URL: BAD})
    scan, flagged, over = scanner(db, fake, member_lookups_per_hour=3)
    scan.submit("m1", links, member=1)
    await scan.wait_idle()
    # new hosts, one link each first (pad.example's first and last link of the message)
    assert sorted(fake.checked) == sorted(["https://a.example/", URL, decoys[0]])
    assert flagged == [(URL, BAD, ["m1"])]
    assert over == ["m1"]
    # over budget for the hour: deferred, reported once
    scan.submit("m2", ["https://b.example/"], member=1)
    scan.submit("m3", ["https://c.example/"], member=2)  # someone else's budget
    await scan.wait_idle()
    assert "https://b.example/" not in fake.checked and "https://c.example/" in fake.checked
    assert over == ["m1"]


async def test_scanner_member_budget_refills_after_an_hour(db):
    clock = [0.0]
    fake = FakeClient()
    scan, _, over = scanner(db, fake, member_lookups_per_hour=1, clock=lambda: clock[0])
    scan.submit("m1", ["https://a.example/", "https://b.example/"], member=1)
    await scan.wait_idle()
    clock[0] += vt.MEMBER_WINDOW_SECONDS + 1
    scan.submit("m2", ["https://b.example/"], member=1)
    await scan.wait_idle()
    assert len(fake.checked) == 2 and fake.checked[-1] == "https://b.example/"
    assert over == ["m1"]


async def test_scanner_full_queue_spills_the_flooder_s_links_and_checks_them_later(
    db, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    monkeypatch.setattr(vt, "QUEUE_MAX", 3)
    hosts = ("busy", "a1", "a2", "a3", "b1", "c1")
    fake = FakeClient({f"https://{h}.example/": BAD if h == "a1" else CLEAN for h in hosts})
    fake.gate = asyncio.Event()
    scan, flagged, _ = scanner(db, fake)

    async def post(item: str, member: int, *urls: str) -> None:
        scan.submit(item, [f"https://{u}.example/" for u in urls], member=member)
        while scan._tasks:  # its cache lookups done, the links queued
            await asyncio.gather(*scan._tasks)

    await post("m0", 9, "busy")
    await asyncio.sleep(0)  # the worker takes busy.example and waits at the gate
    await post("m1", 1, "a1", "a2")
    await post("m2", 2, "b1")
    await post("m3", 1, "a3")  # full: member 1's oldest (a1) is deferred
    await post("m4", 3, "c1")  # full: the oldest of the busiest member (a2) is deferred
    assert await pending_urls(db) == ["https://a1.example/", "https://a2.example/"]
    fake.gate.set()
    await scan.wait_idle()
    # the queue first, then the deferred links, oldest first: none dropped
    checked = [u.split("//")[1].split(".")[0] for u in fake.checked]
    assert checked == ["busy", "b1", "a3", "c1", "a1", "a2"]
    assert flagged == [("https://a1.example/", BAD, ["m1"])]  # its deferred post
    assert await pending_urls(db) == []
    line = (
        "VirusTotal: deferred https://a1[.]example/ (m1) until 2026-12-23T12:00:00+00:00: "
        "queue full"
    )
    assert line in caplog.messages


async def pending_urls(db) -> list[str]:
    rows = await db.fetchall("SELECT url FROM link_checks_pending ORDER BY created_at, rowid")
    return [r["url"] for r in rows]


class Now:
    """The scanner's wall clock (`now`) and monotonic clock, moved together."""

    def __init__(self) -> None:
        self.at = NOW
        self.mono = 0.0

    def __call__(self) -> datetime:
        return self.at

    def clock(self) -> float:
        return self.mono

    def advance(self, delta: timedelta) -> None:
        self.at += delta
        self.mono += delta.total_seconds()


async def test_scanner_spent_quota_defers_until_it_resets(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    now = Now()
    fake = FakeClient({URL: BAD})
    fake.budget.spent = NOW + timedelta(hours=12)
    scan, flagged, _ = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [URL], member=1)
    scan.submit("m2", [URL], member=2)  # joins the check, deferred with it
    await scan.wait_idle()
    assert fake.checked == [] and flagged == []  # no request, nothing dropped
    assert await pending_urls(db) == [URL]
    line = (
        "VirusTotal: deferred https://evil[.]example/login (m1; m2) until "
        "2026-12-24T00:00:00+00:00: VirusTotal quota spent"
    )
    assert line in caplog.messages
    scan.submit("m3", [URL], member=3)  # posted again while spent: deferred too
    await scan.wait_idle()
    now.advance(timedelta(hours=12))
    fake.budget.spent = None
    scan.resume()
    await scan.wait_idle()
    assert fake.checked == [URL]
    assert flagged == [(URL, BAD, ["m1", "m2", "m3"])]
    assert await pending_urls(db) == []
    assert "VirusTotal: retrying deferred https://evil[.]example/login" in caplog.messages


async def test_scanner_429_pause_defers_until_it_ends(db):
    now = Now()
    fake = FakeClient({URL: CLEAN})
    fake.budget.pause = 90.0
    scan, _, _ = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    row = await db.fetchone("SELECT next_try_at, attempts FROM link_checks_pending")
    assert row["next_try_at"] == (NOW + timedelta(seconds=90)).isoformat()
    assert row["attempts"] == 0  # waiting for capacity isn't a failure
    now.advance(timedelta(seconds=90))
    fake.budget.pause = 0.0
    scan.resume()
    await scan.wait_idle()
    assert fake.checked == [URL] and await pending_urls(db) == []


async def test_scanner_member_over_budget_defers_until_the_hour_passes(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    now = Now()
    fake = FakeClient({URL: BAD, "https://a.example/": CLEAN})
    scan, flagged, over = scanner(db, fake, member_lookups_per_hour=1, now=now, clock=now.clock)
    scan.submit("m1", ["https://a.example/", URL], member=1)
    await scan.wait_idle()
    assert fake.checked == ["https://a.example/"] and over == ["m1"]
    line = (
        "VirusTotal: member 1 over 1 requests an hour: 1 link(s) of m1 deferred: "
        "https://evil[.]example/login"
    )
    assert line in caplog.messages
    now.advance(timedelta(minutes=30))
    scan.resume()
    await scan.wait_idle()
    assert fake.checked == ["https://a.example/"]  # not yet: still the member's hour
    now.advance(timedelta(minutes=31))
    scan.resume()
    await scan.wait_idle()
    assert fake.checked == ["https://a.example/", URL]
    assert flagged == [(URL, BAD, ["m1"])]
    # the retry spent the member's lookup: their next new link waits again
    scan.submit("m2", ["https://b.example/"], member=1)
    await scan.wait_idle()
    assert await pending_urls(db) == ["https://b.example/"]


async def test_scanner_restart_resumes_deferred_checks(db):
    now = Now()
    fake = FakeClient({URL: BAD})
    fake.budget.spent = NOW + timedelta(hours=1)
    first, flagged, _ = scanner(db, fake, now=now)
    first.submit("m1", [URL], member=1)
    first.submit("m99", ["https://ok.example/"], member=2)
    await first.wait_idle()
    await first.close()
    assert fake.checked == []
    now.advance(timedelta(hours=1))  # the quota is back
    restarted_client = FakeClient({URL: BAD, "https://ok.example/": CLEAN})
    restarted, flagged, _ = scanner(db, restarted_client, now=now)
    restarted.resume()
    await restarted.wait_idle()
    assert sorted(restarted_client.checked) == [URL, "https://ok.example/"]
    assert flagged == [(URL, BAD, ["m1"])]
    assert await pending_urls(db) == []


async def test_scanner_close_defers_the_links_still_waiting(db):
    fake = FakeClient()
    fake.gate = asyncio.Event()  # the lookup never answers
    scan, _, _ = scanner(db, fake)
    scan.submit("m1", [URL], member=1)
    scan.submit("m2", ["https://queued.example/"], member=1)
    while not fake.calls:
        await asyncio.sleep(0)
    await scan.close()
    assert sorted(await pending_urls(db)) == [
        "https://evil.example/login",
        "https://queued.example/",
    ]
    posts = await vt.deferred_posts(db, URL)
    assert posts == [PostedLink(1, 10, 1, 70, NOW)]


async def test_scanner_retries_failures_with_backoff_then_gives_up(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    now = Now()
    fake = FakeClient({URL: None})  # every lookup fails: no verdict
    scan, flagged, over = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()

    async def retry_at() -> tuple[str, int]:
        row = await db.fetchone("SELECT next_try_at, attempts FROM link_checks_pending")
        return row["next_try_at"], row["attempts"]

    assert await retry_at() == ((NOW + vt.RETRY_FIRST).isoformat(), 1)
    now.advance(vt.RETRY_FIRST)
    scan.resume()
    await scan.wait_idle()
    assert await retry_at() == ((now.at + 2 * vt.RETRY_FIRST).isoformat(), 2)
    for _ in range(50):  # doubling, but never more than RETRY_MAX apart
        now.advance(datetime.fromisoformat((await retry_at())[0]) - now.at)
        scan.resume()
        await scan.wait_idle()
        if not await pending_urls(db):
            break
        assert datetime.fromisoformat((await retry_at())[0]) - now.at <= vt.RETRY_MAX
    assert await pending_urls(db) == []  # given up past DEFERRED_MAX_AGE
    assert await vt.deferred_posts(db, URL) == []
    assert now.at - NOW > vt.DEFERRED_MAX_AGE
    gave_up = [m for m in caplog.messages if "gave up" in m]
    assert gave_up == [
        "VirusTotal: gave up on https://evil[.]example/login (posted by message 1 in channel 10 "
        "by 70): deferred since 2026-12-23T12:00:00+00:00, no verdict"
    ]
    assert flagged == []
    assert over.given_up == [({URL: ["m1"]}, "deferred over 7 days, last: no verdict")]


def test_shown_links_defangs_and_caps():
    urls = [f"https://s{i}.example/" for i in range(7)]
    assert vt.shown_links(urls[:2]) == "https://s0[.]example/, https://s1[.]example/"
    shown = vt.shown_links(urls)
    assert shown.endswith("https://s4[.]example/, +2 more") and "s5" not in shown


async def test_budget_says_when_a_spent_quota_resets_and_how_long_a_pause_lasts():
    clock = Clock()
    spend = budget(clock, per_day=1, per_month=2)
    assert spend.spent_until() is None and spend.paused_for() == 0
    assert await spend.take()
    assert spend.spent_until() == datetime(2026, 12, 24, tzinfo=UTC)
    clock.day += timedelta(days=1)
    assert spend.spent_until() is None
    assert await spend.take()
    assert spend.spent_until() == datetime(2027, 1, 1, tzinfo=UTC)  # the month's
    spend.rate_limited()
    assert spend.paused_for() == vt.MIN_BACKOFF_SECONDS
    clock.now += 20
    assert spend.paused_for() == vt.MIN_BACKOFF_SECONDS - 20


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/x",
        "https://www.threads.com/@nhl",
        "https://www.nhl.com/mapleleafs/news",
        "https://bostonbruins.com/tickets",
        "https://chl.ca/ohl",
        "https://www.thepwhl.com/en/stats",
        "https://vxtwitter.com/a/status/1",
        "https://furryfeetx.com/a/status/1",
        "https://kkinstagram.com/p/abc",
        "https://d.fxtwitter.com/a/status/1",
    ],
)
def test_social_and_first_party_hockey_links_are_never_looked_up(url):
    from urllib.parse import urlsplit

    from vezina.moderation.detectors import domain_matches
    from vezina.moderation.virustotal import SKIP_DOMAINS

    assert domain_matches(urlsplit(url).hostname or "", SKIP_DOMAINS)


def test_link_shorteners_are_still_looked_up():
    from vezina.moderation.detectors import domain_matches
    from vezina.moderation.virustotal import SKIP_DOMAINS

    for host in ("t.co", "bit.ly", "tinyurl.com", "islanders.com", "kraken.com", "instagramez.com"):
        assert domain_matches(host, SKIP_DOMAINS) is None


# --- nested links, member requests, deferred rows ------------------------------


async def test_scanner_checks_a_skipped_redirect_s_destination(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    fake = FakeClient({URL: BAD})
    scan, flagged, _ = scanner(db, fake)
    redirect = "https://www.google.com/url?q=https%3A%2F%2Fevil.example%2Flogin&sa=D"
    scan.submit("m1", [redirect], member=1)
    await scan.wait_idle()
    assert fake.checked == [URL]
    assert flagged == [(URL, BAD, ["m1"])]
    shown = vt.defang_url(redirect)
    assert f"VirusTotal: {shown} (m1) carries https://evil[.]example/login" in caplog.messages


async def test_scanner_counts_a_member_s_requests_not_their_links(db):
    fake = FakeClient({URL: CLEAN}, reports={URL: UrlReport(None)}, pending_polls=1)
    scan, _, over = scanner(db, fake, member_lookups_per_hour=3)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert fake.calls == [f"lookup {URL}", f"submit {URL}", f"poll an:{URL}", f"poll an:{URL}"]
    # 4 requests spent of 3: the member's next link waits for their hour
    scan.submit("m2", ["https://b.example/"], member=1)
    await scan.wait_idle()
    assert "https://b.example/" not in fake.checked and over == ["m2"]
    assert await pending_urls(db) == ["https://b.example/"]


async def test_scanner_refunds_a_lookup_deferred_before_it_was_sent(db):
    fake = FakeClient({URL: CLEAN})
    fake.budget.pause = 90.0  # VirusTotal paused us: deferred before any request
    scan, _, over = scanner(db, fake, member_lookups_per_hour=1)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert fake.calls == [] and over == []
    assert scan.member_lookups.free_in(1) == 0  # the lookup was given back
    row = await db.fetchone("SELECT charge_member FROM link_checks_pending")
    assert row["charge_member"] == 1  # its retry is charged to the member


async def test_scanner_caps_a_member_s_deferred_checks(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    monkeypatch.setattr(vt, "MEMBER_DEFERRED_MAX", 2)
    links = [f"https://l{i}.example/" for i in range(5)]
    fake = FakeClient(dict.fromkeys([*links, "https://other.example/"], CLEAN))
    scan, _, over = scanner(db, fake, member_lookups_per_hour=1)
    scan.submit("m1", links, member=1)
    scan.submit("m2", ["https://other.example/"], member=2)
    await scan.wait_idle()
    pending = await pending_urls(db)
    assert len(pending) == 2 and "https://other.example/" not in pending
    gave_up = [m for m in caplog.messages if "deferred checks already" in m]
    assert len(gave_up) == 2
    assert gave_up[0].startswith("VirusTotal: gave up on https://l")
    assert "member 1 has 2 deferred checks already, the oldest makes room for" in gave_up[0]
    # the flood is reported with the links it pushed out
    assert over == ["m1"] and len(over.links["m1"].evicted) == 2
    assert over.given_up == []  # once: with the message, not as given up too
    # someone else's checks aren't capped by it
    fake.budget.pause = 90.0
    scan.submit("m3", ["https://third.example/"], member=3)
    await scan.wait_idle()
    assert "https://third.example/" in await pending_urls(db)


async def test_scanner_reports_a_check_evicted_by_a_deferral_not_a_new_post(db, monkeypatch):
    """vezina-9nf.73: a check deferred without a new post (VirusTotal paused us,
    no verdict, a full queue) that pushes out the member's oldest deferred one
    reports that one as given up, like the other given-up checks."""
    monkeypatch.setattr(vt, "MEMBER_DEFERRED_MAX", 2)
    links = [f"https://l{i}.example/" for i in range(3)]
    fake = FakeClient(dict.fromkeys(links, CLEAN))
    fake.budget.pause = 90.0  # every lookup deferred, refunded: within the member's budget
    scan, _, over = scanner(db, fake)
    for i, link in enumerate(links, 1):
        scan.submit(f"m{i}", [link], member=1)
        await scan.wait_idle()
    assert await pending_urls(db) == links[1:]
    assert over == []  # no message was over the member's budget
    why = "its member had 2 checks deferred already: the oldest made room for a newer one"
    assert over.given_up == [({links[0]: ["m1"]}, f"{why}, deferred: VirusTotal paused us (429)")]


async def test_scanner_puts_off_a_member_s_due_checks_in_one_go(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    now = Now()
    links = [f"https://l{i}.example/" for i in range(4)]
    fake = FakeClient(dict.fromkeys(links, CLEAN))
    scan, _, _ = scanner(db, fake, member_lookups_per_hour=1, now=now, clock=now.clock)
    scan.submit("m1", links, member=1)
    await scan.wait_idle()
    assert len(fake.checked) == 1 and len(await pending_urls(db)) == 3
    now.advance(timedelta(hours=1, seconds=1))
    caplog.clear()
    scan.resume()
    await scan.wait_idle()
    assert len(fake.checked) == 2  # one lookup freed up: one retry
    until = now.at + timedelta(hours=1)
    line = (
        f"VirusTotal: 2 deferred check(s) of member 1 put off until "
        f"{until.isoformat(timespec='seconds')}: member 1 over 1 requests an hour"
    )
    assert [m for m in caplog.messages if "put off" in m] == [line]
    rows = await db.fetchall("SELECT next_try_at, attempts FROM link_checks_pending")
    assert [(r["next_try_at"], r["attempts"]) for r in rows] == [(until.isoformat(), 0)] * 2


async def test_scanner_puts_off_every_due_check_while_the_quota_is_spent(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    now = Now()
    fake = FakeClient()
    fake.budget.spent = NOW + timedelta(hours=1)
    scan, _, _ = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [f"https://l{i}.example/" for i in range(3)], member=1)
    await scan.wait_idle()
    assert len(await pending_urls(db)) == 3
    now.advance(timedelta(hours=1))
    fake.budget.spent = NOW + timedelta(days=1)  # spent again (the month's, say)
    caplog.clear()
    scan.resume()
    await scan.wait_idle()
    assert fake.calls == []
    line = (
        "VirusTotal: 3 deferred check(s) put off until 2026-12-24T12:00:00+00:00: "
        "VirusTotal quota spent"
    )
    assert [m for m in caplog.messages if "put off" in m] == [line]


async def test_scanner_put_off_gives_up_checks_deferred_too_long(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    old = NOW - vt.DEFERRED_MAX_AGE - timedelta(minutes=1)
    await db.execute(
        "INSERT INTO link_checks_pending (url, created_at, next_try_at) VALUES (?, ?, ?)",
        (URL, old.isoformat(), old.isoformat()),
    )
    await db.execute(
        "INSERT INTO link_check_posts (url, guild_id, channel_id, message_id, author_id, "
        "posted_at) VALUES (?, 1, 10, 5, 70, ?)",
        (URL, old.isoformat()),
    )
    fake = FakeClient()
    fake.budget.spent = NOW + timedelta(hours=1)
    scan, _, over = scanner(db, fake)
    scan.resume()
    await scan.wait_idle()
    assert await pending_urls(db) == [] and await vt.deferred_posts(db, URL) == []
    gave_up = [m for m in caplog.messages if "gave up" in m]
    assert gave_up == [
        f"VirusTotal: gave up on https://evil[.]example/login (posted by message 5 in channel "
        f"10 by 70): deferred since {old.isoformat(timespec='seconds')}, VirusTotal quota spent"
    ]
    # its message is left up unchecked: reported, not only logged
    assert over.given_up == [({URL: ["m5"]}, "deferred over 7 days, last: VirusTotal quota spent")]


async def test_scanner_worker_survives_a_failing_step(db, monkeypatch, caplog):
    fake = FakeClient()
    scan, _, _ = scanner(db, fake)
    failures = []

    async def idle_fails() -> float | None:
        failures.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(scan, "_idle_seconds", idle_fails)
    scan.submit("m1", ["https://a.example/"], member=1)
    await scan.wait_idle()
    while not failures:
        await asyncio.sleep(0)
    scan.submit("m2", ["https://b.example/"], member=1)
    await scan.wait_idle()
    assert fake.checked == ["https://a.example/", "https://b.example/"]
    assert "VirusTotal link check step failed" in caplog.messages
    await scan.close()


async def test_deferred_checks_are_indexed(db):
    rows = await db.fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'link_checks_pending'"
    )
    names = {r["name"] for r in rows}
    assert {"link_checks_pending_created", "link_checks_pending_member"} <= names
    plan = await db.fetchall(
        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM link_checks_pending WHERE charge_member = ?",
        (1,),
    )
    assert any("link_checks_pending_member" in r["detail"] for r in plan)


async def test_scanner_skips_unbanned_and_banned_redirect_destinations(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    bans = LinkBans()
    await bans.add(db, "https://ok.example/x", source="virustotal", score="14/94")
    assert await bans.remove(db, "https://ok.example/x", by=7) == 1
    await bans.add(db, URL, source="moderator")
    fake = FakeClient()
    scan, _, _ = scanner(db, fake, link_bans=lambda: bans)
    redirects = [
        "https://r.example/?u=https%3A%2F%2Fok.example%2Fx",
        "https://www.google.com/url?q=https://evil.example/login",
    ]
    scan.submit("m1", redirects, member=1)
    await scan.wait_idle()
    assert fake.checked == ["https://r.example/?u=https%3A%2F%2Fok.example%2Fx"]
    assert (
        "VirusTotal: not checking https://ok[.]example/x (m1): unbanned by a moderator"
        in caplog.messages
    )
    assert any(
        "not checking https://evil[.]example/login (m1): already banned" in m
        for m in caplog.messages
    )


# --- floods, caps and dropped members ------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "https://www.google.com/amp/s/evil.example/login",
        "https://www.google.com/url?q=evil.example/login",
    ],
)
async def test_whole_site_ban_covers_a_redirect_destination_without_a_scheme(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.example/", source="moderator")
    assert bans.find_in_text(text) is not None
    at = datetime(2026, 1, 1, tzinfo=UTC)
    verdict = BannedLinkDetector(bans).check(MessageInfo(1, 2, 3, text, (), at, at), UserHistory())
    assert verdict is not None and verdict.severity == Severity.HIGH
    assert verdict.reason.startswith("banned link (inside another link): evil[.]example")


async def test_scanner_checks_a_redirect_destination_without_a_scheme(db):
    fake = FakeClient({URL: BAD})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", ["https://www.google.com/amp/s/evil.example/login"], member=1)
    await scan.wait_idle()
    assert fake.checked == [URL] and flagged == [(URL, BAD, ["m1"])]


async def test_scanner_link_flood_cannot_push_out_a_later_link(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    monkeypatch.setattr(vt, "MEMBER_DEFERRED_MAX", 4)
    now = Now()
    junk = [f"https://j{i}.junk.example/" for i in range(5)]
    fake = FakeClient({**dict.fromkeys(junk, CLEAN), URL: BAD})
    scan, flagged, over = scanner(db, fake, member_lookups_per_hour=1, now=now, clock=now.clock)
    scan.submit("m1", junk, member=666)  # one looked up, four deferred: the cap
    await scan.wait_idle()
    assert len(await pending_urls(db)) == 4
    assert over == ["m1"] and over.links["m1"].evicted == ()
    scan.submit("m2", [URL], member=666)
    await scan.wait_idle()
    pending = await pending_urls(db)
    assert URL in pending and len(pending) == 4  # the oldest junk made room for it
    # reported though within the member's hour: a flood, every time
    assert over == ["m1", "m2"]
    assert over.links["m2"].deferred == (URL,) and len(over.links["m2"].evicted) == 1
    room = "the oldest makes room for https://evil[.]example/login"
    assert any(room in m for m in caplog.messages)
    for _ in range(5):
        now.advance(timedelta(hours=1, seconds=1))
        scan.resume()
        await scan.wait_idle()
    assert flagged == [(URL, BAD, ["m2"])]  # checked and acted on in the end


async def test_scanner_looks_up_at_most_message_links_max_of_a_message(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    monkeypatch.setattr(vt, "MESSAGE_LINKS_MAX", 3)
    pad = [f"https://pad.example/{i}" for i in range(4)]
    links = [*pad, "https://a.example/", URL]
    fake = FakeClient({**dict.fromkeys(links, CLEAN), URL: BAD})
    scan, flagged, over = scanner(db, fake, member_lookups_per_hour=100)
    scan.submit("m1", links, member=1)
    await scan.wait_idle()
    # the most telling (new hosts, one link each, from the ends): the rest never
    assert sorted(fake.checked) == sorted([pad[0], "https://a.example/", URL])
    assert flagged == [(URL, BAD, ["m1"])]
    assert over == ["m1"] and sorted(over.links["m1"].given_up) == pad[1:]
    assert over.links["m1"].deferred == () and await pending_urls(db) == []
    line = "VirusTotal: gave up on 3 link(s) of m1: over 3 in one message: "
    assert any(m.startswith(line) for m in caplog.messages)
    scan.submit("m2", [f"https://more.example/{i}" for i in range(4)], member=1)
    await scan.wait_idle()
    assert over == ["m1", "m2"]  # every message with links given up is reported


async def test_scanner_still_checks_a_given_up_link_another_message_joined(db, monkeypatch):
    """m2 posts a link m1 (a flood) gives up while m1's links are still being
    admitted: m2 joined that check, so it is still checked, as m2's own."""
    monkeypatch.setattr(vt, "MESSAGE_LINKS_MAX", 3)
    pad = [f"https://pad.example/{i}" for i in range(4)]
    links = [*pad, "https://a.example/", URL]
    fake = FakeClient({**dict.fromkeys(links, CLEAN), pad[2]: BAD})
    budget = {"member_lookups_per_hour": 100, "member_requests_per_day": 100}
    scan, flagged, over = scanner(db, fake, **budget)
    scan.submit("m1", links, member=1)
    scan.submit("m2", [pad[2]], member=2)  # before m1's admission ran: joins its check
    await scan.wait_idle()
    assert over == ["m1"] and pad[2] in over.links["m1"].given_up  # m1: never checked
    assert pad[2] in fake.checked
    assert flagged == [(pad[2], BAD, ["m2"])]
    # charged to m2's poster (`post_of`: member 70), one lookup of their 100
    assert scan.member_lookups.grant(70, 100) == 99


async def test_scanner_tells_which_messages_still_wait_for_a_verdict(db, monkeypatch):
    now = Now()
    fake = FakeClient({URL: BAD, "https://ok.example/": CLEAN})
    fake.gate = asyncio.Event()
    fake.budget.pause = 90.0  # m1's link deferred
    scan, _, _ = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", ["https://later.example/"], member=1)
    await scan.wait_idle()
    fake.budget.pause = 0.0
    scan.submit("m2", [URL], member=2)  # being checked in memory
    while not fake.calls:
        await asyncio.sleep(0)
    assert await scan.unchecked([1, 2, 3]) == {1, 2}
    assert await scan.unchecked([]) == set()
    fake.gate.set()
    await scan.wait_idle()
    assert await scan.unchecked([1, 2, 3]) == {1}  # m2 answered; m1 still deferred

    async def unreadable(*args: Any) -> list[Any]:
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(db, "fetchall", unreadable)
    assert await scan.unchecked([2, 3]) == {2, 3}  # can't tell: none counts as checked


async def test_scanner_backs_off_when_due_checks_cannot_be_put_off(db, monkeypatch, caplog):
    """The quota spent and the database refusing the put-off: the worker waits
    MIN_BACKOFF_SECONDS instead of picking the same due check again at once."""
    now = Now()
    fake = FakeClient()
    fake.budget.spent = NOW + timedelta(hours=1)
    scan, _, _ = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert await pending_urls(db) == [URL]
    now.advance(timedelta(hours=1))
    fake.budget.spent = NOW + timedelta(days=1)  # spent again
    attempts = []

    async def refused(sql: str, params: Any = ()) -> int:
        attempts.append(sql)
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "execute_count", refused)
    scan.resume()
    for _ in range(30):
        await asyncio.sleep(0.001)
    await scan.close()
    assert len(attempts) == 1  # then a minute's wait, not a busy loop
    assert caplog.messages.count("putting off the deferred VirusTotal checks failed") == 1


def test_member_lookups_cap_a_member_s_day_too():
    clock = [0.0]
    lookups = vt.MemberLookups(10, 15, clock=lambda: clock[0])
    assert lookups.grant(1, 12) == 10
    assert lookups.over(1) == "member 1 over 10 requests an hour"
    assert lookups.free_in(1) == vt.MEMBER_WINDOW_SECONDS
    clock[0] += vt.MEMBER_WINDOW_SECONDS + 1
    assert lookups.grant(1, 12) == 5  # the rest of the day's 15
    assert lookups.over(1) == "member 1 over 15 requests a day"
    day_left = vt.MEMBER_DAY_SECONDS - vt.MEMBER_WINDOW_SECONDS - 1
    assert lookups.free_in(1) == pytest.approx(day_left)
    assert lookups.grant(2, 1) == 1  # someone else's day
    clock[0] = vt.MEMBER_DAY_SECONDS + 1  # the first 10 are a day old
    assert lookups.grant(1, 12) == 10


async def test_scanner_one_member_cannot_spend_much_of_the_day_s_quota(db):
    """Two messages of 60 new links each, every one unknown to VirusTotal (a
    lookup, a submit and a poll): the member's day of requests, then nothing."""
    now = Now()
    links = [f"https://{s}{i}.attacker.example/" for s in "ab" for i in range(60)]
    fake = FakeClient(dict.fromkeys(links, CLEAN), reports=dict.fromkeys(links, UrlReport(None)))
    scan, _, over = scanner(db, fake, now=now, clock=now.clock)  # 10 an hour, 50 a day
    scan.submit("m1", links[:60], member=666)
    scan.submit("m2", links[60:], member=666)
    await scan.wait_idle()
    for _ in range(23):
        now.advance(timedelta(hours=1))
        scan.resume()
        await scan.wait_idle()
    assert 50 <= len(fake.calls) <= 52  # an analysis under way isn't stopped
    assert over == ["m1", "m2"]
    assert [len(over.links[m].given_up) for m in over] == [40, 40]
    assert len(await pending_urls(db)) <= 2 * vt.MESSAGE_LINKS_MAX


def by_author(item: str) -> PostedLink:
    """Item "m21" is message 21, by member 2."""
    message_id = int(item.removeprefix("m"))
    return PostedLink(1, 10, message_id, message_id // 10, NOW)


async def test_scanner_drop_member_forgets_their_deferred_checks(db):
    fake = FakeClient()
    fake.budget.pause = 90.0  # every check deferred
    scan, _, _ = scanner(db, fake, post_of=by_author)
    scan.submit("m11", ["https://a.example/", "https://shared.example/"], member=1)
    scan.submit("m21", ["https://shared.example/", "https://b.example/"], member=2)
    await scan.wait_idle()
    assert len(await pending_urls(db)) == 3
    dropped = await scan.drop_member(1)
    # their posts no check covers any more (for the cog to delete), by link
    assert {url: [p.message_id for p in posts] for url, posts in dropped.items()} == {
        "https://a.example/": [11],
        "https://shared.example/": [11],
    }
    assert sorted(await pending_urls(db)) == ["https://b.example/", "https://shared.example/"]
    # posted by someone else too: kept, now charged to them
    row = await db.fetchone(
        "SELECT charge_member FROM link_checks_pending WHERE url = 'https://shared.example/'"
    )
    assert row["charge_member"] == 2
    posts = await vt.deferred_posts(db, "https://shared.example/")
    assert [p.message_id for p in posts] == [21]


async def test_scanner_drop_member_drops_their_queued_links(db):
    fake = FakeClient()
    fake.gate = asyncio.Event()
    scan, _, _ = scanner(db, fake, post_of=by_author)
    scan.submit("m21", ["https://busy.example/"], member=2)
    while not fake.calls:  # the worker waits at the gate
        await asyncio.sleep(0)
    scan.submit("m11", ["https://a.example/"], member=1)
    scan.submit("m12", ["https://b.example/"], member=1)
    scan.submit("m22", ["https://b.example/"], member=2)  # joins: someone else's post too
    while scan._tasks:
        await asyncio.gather(*scan._tasks)
    dropped = await scan.drop_member(1)
    # a.example's queued check went with its post; b.example's stays for m22 (and m12)
    assert {url: [p.message_id for p in posts] for url, posts in dropped.items()} == {
        "https://a.example/": [11]
    }
    fake.gate.set()
    await scan.wait_idle()
    assert fake.checked == ["https://busy.example/", "https://b.example/"]


async def test_scanner_drop_member_lets_a_check_under_way_act(db):
    """A check already sent when its poster is dropped still acts on its posts."""
    fake = FakeClient({URL: BAD})
    fake.gate = asyncio.Event()
    scan, flagged, _ = scanner(db, fake, post_of=by_author)
    scan.submit("m11", [URL], member=1)
    while not fake.calls:  # its lookup is under way
        await asyncio.sleep(0)
    scan.submit("m12", [URL], member=1)  # joins it
    assert await scan.drop_member(1) == {}
    fake.gate.set()
    await scan.wait_idle()
    assert flagged == [(URL, BAD, ["m11", "m12"])]


@pytest.mark.parametrize("analysed", [NOW - timedelta(days=400), None])
async def test_scanner_acts_on_an_old_flagging_result_without_a_rescan(db, caplog, analysed):
    """By default (rescan_flagged_after_days 0) VirusTotal's flagging result is
    acted on however old: only its lookup is spent."""
    caplog.set_level(logging.INFO, logger=vt.__name__)
    fake = FakeClient({URL: CLEAN}, reports={URL: UrlReport(BAD, analysed)})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert fake.calls == [f"lookup {URL}"]
    assert flagged == [(URL, BAD, ["m1"])]
    shown = "unknown date" if analysed is None else "2025-11-18T12:00+00:00"
    line = (
        f"VirusTotal: https://evil[.]example/login flagged by its result of {shown}: not rescanned"
    )
    assert line in caplog.messages


@pytest.mark.parametrize(("age_days", "rescanned"), [(29, False), (31, True)])
async def test_scanner_rescans_flagging_results_past_rescan_flagged_after_days(
    db, age_days, rescanned
):
    fake = FakeClient({URL: CLEAN}, reports={URL: UrlReport(BAD, NOW - timedelta(days=age_days))})
    scan, flagged, _ = scanner(db, fake, rescan_flagged_after_days=30)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert (f"submit {URL}" in fake.calls) is rescanned
    # rescanned: the new analysis (clean) is the answer, the old flag never acted on
    assert flagged == ([] if rescanned else [(URL, BAD, ["m1"])])


@pytest.mark.parametrize(("hours", "rescanned"), [(5, False), (7, True)])
async def test_scanner_rescans_clean_results_past_rescan_clean_after_hours(db, hours, rescanned):
    fake = FakeClient({URL: CLEAN}, reports={URL: UrlReport(CLEAN, NOW - timedelta(hours=hours))})
    scan, _, _ = scanner(db, fake, rescan_clean_after_hours=6)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert (f"submit {URL}" in fake.calls) is rescanned


async def test_build_link_scanner_takes_the_rescan_ages(db):
    config = VirusTotalConfig(api_key="k", rescan_clean_after_hours=6, rescan_flagged_after_days=30)
    scan = vt.build_link_scanner(config, db, AsyncMock(), post_of=post_of)
    assert scan.rescan_clean_after == timedelta(hours=6)
    assert scan.rescan_flagged_after == timedelta(days=30)
    await scan.client.close()
    scan = vt.build_link_scanner(VirusTotalConfig(api_key="k"), db, AsyncMock(), post_of=post_of)
    assert scan.rescan_clean_after == timedelta(hours=24) and scan.rescan_flagged_after is None
    await scan.client.close()


async def test_scanner_retries_checks_that_failed_least_first(db):
    """Checks made to fail (retried again and again) can't starve a later link."""
    earlier = (NOW - timedelta(hours=2)).isoformat()
    rows = (("https://junk.example/", 3, earlier), (URL, 0, NOW.isoformat()))
    for url, attempts, created in rows:
        await db.execute(
            "INSERT INTO link_checks_pending (url, created_at, attempts, next_try_at) "
            "VALUES (?, ?, ?, ?)",
            (url, created, attempts, NOW.isoformat()),
        )
    fake = FakeClient({URL: BAD, "https://junk.example/": CLEAN})
    scan, _, _ = scanner(db, fake)
    scan.resume()
    await scan.wait_idle()
    assert fake.checked == [URL, "https://junk.example/"]


# --- Discord attachments: checked unsigned, VirusTotal asked about the signed link


ATTACHMENT = "https://cdn.discordapp.com/attachments/1/2/setup.exe"


def signed_link(expires: datetime, signature: str = "aa") -> str:
    """ATTACHMENT signed until `expires` (Discord's `ex`: hex Unix seconds)."""
    issued = int((expires - timedelta(days=1)).timestamp())
    return f"{ATTACHMENT}?ex={int(expires.timestamp()):x}&is={issued:x}&hm={signature}"


LIVE = signed_link(NOW + timedelta(hours=20))


@pytest.mark.parametrize(
    ("signed", "expired"),
    [
        (LIVE, False),
        (signed_link(NOW), True),
        (signed_link(NOW - timedelta(hours=1)), True),
        (f"{ATTACHMENT}?is=1&hm=2", False),  # no expiry: assumed live
        (f"{ATTACHMENT}?ex=zz&is=1&hm=2", False),
    ],
)
def test_signature_expired_reads_discord_s_ex(signed, expired):
    assert vt.signature_expired(signed, NOW) is expired


async def test_scanner_asks_virustotal_about_an_attachment_s_signed_link(db):
    fake = FakeClient({LIVE: BAD})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [ATTACHMENT], member=1, signed={ATTACHMENT: LIVE})
    await scan.wait_idle()
    assert fake.calls == [f"lookup {LIVE}"]
    assert flagged == [(ATTACHMENT, BAD, ["m1"])]  # judged as the file, unsigned
    # a flagging result is cached: a repost with a new signature is caught at once
    again = signed_link(NOW + timedelta(hours=23), "bb")
    scan.submit("m2", [ATTACHMENT], member=1, signed={ATTACHMENT: again})
    await scan.wait_idle()
    assert fake.calls == [f"lookup {LIVE}"]
    assert flagged[-1] == (ATTACHMENT, BAD, ["m2"])


async def test_scanner_submits_an_attachment_s_signed_link(db):
    fake = FakeClient({LIVE: CLEAN}, reports={LIVE: UrlReport(None)})
    scan, _, _ = scanner(db, fake)
    scan.submit("m1", [ATTACHMENT], member=1, signed={ATTACHMENT: LIVE})
    await scan.wait_idle()
    assert fake.calls == [f"lookup {LIVE}", f"submit {LIVE}", f"poll an:{LIVE}"]


async def test_scanner_never_caches_a_clean_attachment(db):
    again = signed_link(NOW + timedelta(hours=23), "bb")
    fake = FakeClient({LIVE: CLEAN, again: CLEAN})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [ATTACHMENT], member=1, signed={ATTACHMENT: LIVE})
    await scan.wait_idle()
    assert await db.fetchone("SELECT url FROM link_scans") is None
    # VirusTotal may have got an error page: the repost is checked again
    scan.submit("m2", [ATTACHMENT], member=1, signed={ATTACHMENT: again})
    await scan.wait_idle()
    assert fake.calls == [f"lookup {LIVE}", f"lookup {again}"]
    assert flagged == []


@pytest.mark.parametrize(
    ("signed", "why", "reported"),
    [
        ({}, "Discord attachment without a signed link", []),  # a dead link: nothing to see
        (
            {ATTACHMENT: signed_link(NOW - timedelta(minutes=1))},
            "its signed link expired (Discord serves the file no more)",
            [({ATTACHMENT: ["m1"]}, "its signed Discord link expired")],
        ),
    ],
)
async def test_scanner_gives_up_an_attachment_without_a_live_signed_link(
    db, caplog, signed, why, reported
):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    fake = FakeClient({ATTACHMENT: CLEAN})
    scan, flagged, over = scanner(db, fake, member_lookups_per_hour=1)
    scan.submit("m1", [ATTACHMENT], member=1, signed=signed)
    await scan.wait_idle()
    assert fake.calls == [] and flagged == []  # no request: no false clean either
    assert await pending_urls(db) == []
    shown = vt.defang_url(ATTACHMENT)
    assert f"VirusTotal: gave up on {shown} (posted by m1): {why}" in caplog.messages
    assert scan.member_lookups.free_in(1) == 0  # its lookup was given back
    assert over.given_up == reported


async def test_scanner_keeps_an_attachment_s_latest_signed_link_while_deferred(db):
    now = Now()
    newer = signed_link(NOW + timedelta(hours=23), "bb")
    fake = FakeClient({newer: BAD})
    fake.budget.pause = 90.0  # every check deferred
    scan, flagged, _ = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [ATTACHMENT], member=1, signed={ATTACHMENT: LIVE})
    await scan.wait_idle()
    scan.submit("m2", [ATTACHMENT], member=1, signed={ATTACHMENT: newer})
    await scan.wait_idle()
    # nested in a redirect: no signed link of its own, the deferred one stays
    scan.submit("m3", [ATTACHMENT], member=1)
    await scan.wait_idle()
    row = await db.fetchone("SELECT url, signed_url FROM link_checks_pending")
    assert (row["url"], row["signed_url"]) == (ATTACHMENT, newer)
    fake.budget.pause = 0.0
    now.advance(timedelta(minutes=2))
    scan.resume()
    await scan.wait_idle()
    assert fake.calls == [f"lookup {newer}"]
    assert flagged == [(ATTACHMENT, BAD, ["m1", "m2", "m3"])]
    assert await pending_urls(db) == []


async def test_scanner_gives_up_a_deferred_attachment_once_its_signature_expired(db, caplog):
    caplog.set_level(logging.INFO, logger=vt.__name__)
    now = Now()
    fake = FakeClient({LIVE: CLEAN})
    fake.budget.spent = NOW + timedelta(days=1)  # deferred past the signature's expiry
    scan, flagged, over = scanner(db, fake, now=now, clock=now.clock)
    scan.submit("m1", [ATTACHMENT], member=1, signed={ATTACHMENT: LIVE})
    await scan.wait_idle()
    assert await pending_urls(db) == [ATTACHMENT]
    fake.budget.spent = None
    now.advance(timedelta(days=1))
    scan.resume()
    await scan.wait_idle()
    assert fake.calls == [] and flagged == []
    assert await pending_urls(db) == [] and await vt.deferred_posts(db, ATTACHMENT) == []
    assert await db.fetchone("SELECT url FROM link_scans") is None
    assert any(
        m.startswith(f"VirusTotal: gave up on {vt.defang_url(ATTACHMENT)} (posted by message 1")
        and m.endswith("its signed link expired (Discord serves the file no more)")
        for m in caplog.messages
    )
    # an uploaded file still shows in its message: left up unchecked, reported
    assert over.given_up == [({ATTACHMENT: ["m1"]}, "its signed Discord link expired")]


def redirect_to(target: str) -> str:
    """A Google redirect to `target` (its query encoded, as Google writes it), as
    `extract_urls` reads it from a message."""
    [url] = extract_urls(f"https://www.google.com/url?q={quote(target, safe='')}")
    return url


def test_nested_signed_cdn_urls_keep_a_nested_attachment_s_signature():
    archived = f"https://web.archive.org/web/2020/{LIVE}"
    assert vt.nested_signed_cdn_urls(redirect_to(LIVE)) == {ATTACHMENT: LIVE}
    assert vt.nested_signed_cdn_urls(archived) == {ATTACHMENT: LIVE}
    assert vt.nested_urls(redirect_to(LIVE)) == [ATTACHMENT]  # checked unsigned
    assert vt.nested_signed_cdn_urls(redirect_to(ATTACHMENT)) == {}
    assert vt.nested_signed_cdn_urls(redirect_to("https://evil.example/x?hm=1")) == {}


def test_nested_signed_cdn_urls_skip_a_signature_cut_short():
    """Unencoded in a redirect's query, `&is=&hm=` are the redirect's own: the
    destination carries `?ex=` only and gets Discord's error page."""
    [cut] = extract_urls(f"https://www.google.com/url?q={LIVE}")
    assert vt.nested_urls(cut) == [ATTACHMENT]
    assert vt.nested_signed_cdn_urls(cut) == {}


async def test_scanner_asks_virustotal_about_an_attachment_nested_in_a_redirect(db):
    fake = FakeClient({LIVE: BAD})
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [redirect_to(LIVE)], member=1)
    await scan.wait_idle()
    assert fake.calls == [f"lookup {LIVE}"]
    assert flagged == [(ATTACHMENT, BAD, ["m1"])]


async def test_scanner_prefers_an_attachment_s_posted_signed_link_to_a_nested_one(db):
    nested = signed_link(NOW + timedelta(hours=23), "bb")
    fake = FakeClient({LIVE: BAD, nested: BAD})
    scan, _, _ = scanner(db, fake)
    scan.submit("m1", [redirect_to(nested), ATTACHMENT], member=1, signed={ATTACHMENT: LIVE})
    await scan.wait_idle()
    assert fake.calls == [f"lookup {LIVE}"]
