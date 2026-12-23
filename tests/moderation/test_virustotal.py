"""VirusTotal link checks: score maths, skipped sites, the request budget, the
client (httpx.MockTransport), the cache and the background scanner."""

import asyncio
import base64
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from vezina.moderation import virustotal as vt
from vezina.moderation.linkbans import LinkBans
from vezina.moderation.unmask import extract_urls
from vezina.moderation.virustotal import (
    LinkScanner,
    PostedLink,
    RequestBudget,
    Score,
    SpentQuota,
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


def client(handler, clock: Clock | None = None, per_day: int = 500) -> VirusTotalClient:
    clock = clock or Clock()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VirusTotalClient("secret", budget(clock, per_minute=100, per_day=per_day), http)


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


def scanner(db, fake: FakeClient, **kwargs: Any) -> tuple[LinkScanner[str], Flagged, list[str]]:
    """The scanner, what it flagged (deferred posts as "m<id>" after the
    items) and the items over their member's budget."""
    flagged: Flagged = []
    over: list[str] = []

    async def on_flagged(url: str, score: Score, items: list[str], posts: list[PostedLink]) -> None:
        flagged.append((url, score, [*items, *(f"m{p.message_id}" for p in posts)]))

    async def on_over_budget(item: str) -> None:
        over.append(item)

    vt_client: Any = fake
    options: dict[str, Any] = {
        "threshold": 10,
        "clean_days": 1,
        "poll_delays": (0.0, 0.001, 0.001),
        "on_over_budget": on_over_budget,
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
    assert scan.submit("m1", links, member=1) == 1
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
    assert scan.submit("m1", [URL], member=1) == 1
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
    assert scan.submit("m1", links, member=1) == 2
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


async def test_scanner_analysis_never_done_keeps_the_older_result(db):
    stale = NOW - timedelta(days=vt.STALE_DAYS + 1)
    fake = FakeClient(reports={URL: UrlReport(BAD, stale)}, pending_polls=99)
    scan, flagged, _ = scanner(db, fake)
    scan.submit("m1", [URL], member=1)
    await scan.wait_idle()
    assert fake.calls.count(f"poll an:{URL}") == 3  # one per poll delay
    assert flagged == [(URL, BAD, ["m1"])]


@pytest.mark.parametrize(
    ("age", "left", "rescanned"),
    [
        (timedelta(hours=2), 500, False),  # a fresh clean result
        (timedelta(days=2), 500, True),  # an old clean result: rescanned
        (timedelta(days=2), vt.RESCAN_RESERVE, False),  # but not with the last requests
        (timedelta(days=20), 500, False),  # a flagging one is good for STALE_DAYS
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
    assert scan.submit("m1", extract_urls(f"{decoys} {URL}"), member=1) == 1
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
        "VirusTotal: member 1 over 1 new links an hour: 1 link(s) of m1 deferred: "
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
    scan, flagged, _ = scanner(db, fake, now=now, clock=now.clock)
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
        now.at = datetime.fromisoformat((await retry_at())[0])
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
