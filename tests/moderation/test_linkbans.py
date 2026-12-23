from datetime import UTC, datetime

import pytest

from vezina.moderation.detectors import MessageInfo, Severity, UserHistory
from vezina.moderation.linkbans import (
    SHARED_HOSTS,
    BannedLinkDetector,
    LinkBans,
    ban_flagged_scans,
    normalise_target,
)
from vezina.moderation.virustotal import SKIP_DOMAINS


def info(text: str) -> MessageInfo:
    t = datetime(2026, 1, 1, tzinfo=UTC)
    return MessageInfo(1, 2, 3, text, (), t, t)


async def scan(db, url: str) -> None:
    await db.execute(
        "INSERT INTO link_scans (url, malicious, suspicious, harmless, undetected, checked_at) "
        "VALUES (?, 14, 0, 80, 0, '2026-01-01T00:00:00+00:00')",
        (url,),
    )


async def scanned(db) -> set[str]:
    return {r["url"] for r in await db.fetchall("SELECT url FROM link_scans")}


async def test_a_ban_covers_the_whole_host_and_its_subdomains(db):
    bans = LinkBans()
    ban = await bans.add(db, "https://evil.com/login", source="virustotal", score="14/94")
    assert ban is not None and ban.host_wide and ban.host == "evil.com"
    assert bans.match(["https://evil.com/other"]) == ban
    assert bans.match(["https://cdn.evil.com/x"]) == ban
    assert bans.match([], ["shop.evil.com"]) == ban
    assert bans.match(["https://notevil.com/login", "https://evil.com.example/"]) is None


async def test_www_is_dropped_from_the_banned_host(db):
    bans = LinkBans()
    ban = await bans.add(db, "https://www.evil.com/x", source="moderator", by=5)
    assert ban is not None and ban.host == "evil.com"
    assert bans.match(["https://evil.com/y"]) == ban


@pytest.mark.parametrize(
    "url", ["https://bad.github.io/x", "https://bit.ly/abc", "https://cdn.discordapp.com/a/b.png"]
)
async def test_shared_hosts_are_banned_by_exact_url_only(db, url):
    bans = LinkBans()
    ban = await bans.add(db, url, source="virustotal", score="12/94")
    assert ban is not None and not ban.host_wide
    assert bans.match([url]) == ban
    assert bans.match([url + "2"]) is None


async def test_skip_listed_domains_are_never_host_banned(db):
    assert "youtube.com" in SKIP_DOMAINS and "youtube.com" not in SHARED_HOSTS
    bans = LinkBans(skip_domains=["example.org"])
    for url in ("https://m.youtube.com/watch?v=x", "https://example.org/x"):
        ban = await bans.add(db, url, source="moderator")
        assert ban is not None and not ban.host_wide
    assert bans.match(["https://m.youtube.com/watch?v=y", "https://example.org/y"]) is None


async def test_bans_are_stored_and_loaded(db):
    await LinkBans().add(db, "https://evil.com/x", source="virustotal", score="14/94")
    bans = LinkBans()
    await bans.load(db)
    (ban,) = bans.list()
    assert (ban.url, ban.source, ban.score, ban.host_wide) == (
        "https://evil.com/x",
        "virustotal",
        "14/94",
        True,
    )
    assert ban.label == "evil[.]com (whole site)" and ban.origin == "virustotal 14/94"


async def test_a_covered_url_is_already_banned(db):
    bans = LinkBans()
    assert await bans.add(db, "https://evil.com/x", source="moderator") is not None
    assert await bans.add(db, "https://evil.com/x", source="virustotal") is None
    assert await bans.add(db, "https://a.evil.com/y", source="virustotal") is None
    assert len(bans.list()) == 1


async def test_remove_by_url_clears_its_scan(db):
    bans = LinkBans()
    await bans.add(db, "https://bad.github.io/x", source="virustotal")
    await scan(db, "https://bad.github.io/x")
    await scan(db, "https://other.com/")
    assert await bans.remove(db, "hxxps://bad.github.io/x") == 1
    assert bans.match(["https://bad.github.io/x"]) is None
    assert await db.fetchall("SELECT * FROM link_bans") == []
    assert await scanned(db) == {"https://other.com/"}


async def test_remove_by_host_clears_every_ban_and_scan_on_it(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="virustotal")
    await bans.add(db, "https://bad.github.io/y", source="virustotal")
    for url in (
        "https://evil.com/x",
        "https://www.evil.com/z",
        "https://a.evil.com/",
        "https://notevil.com/",
    ):
        await scan(db, url)
    assert await bans.remove(db, "evil.com") == 1
    assert bans.match(["https://evil.com/x"]) is None
    assert bans.match(["https://bad.github.io/y"]) is not None
    assert await scanned(db) == {"https://notevil.com/"}


async def test_remove_by_url_keeps_the_host_wide_ban_of_another_url(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="virustotal")
    assert await bans.remove(db, "https://evil.com/other") == 0
    assert bans.match(["https://evil.com/other"]) is not None


def test_normalise_target():
    assert normalise_target("Evil.COM") == (None, "evil.com")
    assert normalise_target("https://www.evil.com/") == (None, "evil.com")
    # as /linkban list shows it
    assert normalise_target("`hxxps://evil[.]com/x`") == ("https://evil.com/x", "evil.com")
    assert normalise_target("evil(dot)com") == (None, "evil.com")
    assert normalise_target("evil.com/x?a=1") == ("https://evil.com/x?a=1", "evil.com")
    assert normalise_target("not a link") == (None, None)


@pytest.mark.parametrize(
    "text",
    [
        "free nitro https://evil.com/claim",
        "free nitro https://ev%69l.com/claim",  # percent-encoded host
        "free nitro https://evil\uff0ecom/claim",  # fullwidth dot
        "free nitro evil\u3002com",  # bare host, ideographic dot
        "free nitro https://login.evil.com/",
    ],
)
async def test_detector_catches_obfuscated_forms(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="virustotal", score="14/94")
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is not None
    assert verdict.severity == Severity.SECURITY and verdict.detector == "banned_link"
    assert verdict.reason == "banned link: evil[.]com (whole site) (virustotal 14/94)"
    assert verdict.message_ids == (1,)


async def test_detector_reports_a_quoted_link_as_high(db):
    bans = LinkBans()
    await bans.add(db, "https://bad.github.io/x", source="moderator")
    detector = BannedLinkDetector(bans)
    for text in ("is `https://bad.github.io/x` a scam?", "hxxps://bad.github.io/x"):
        verdict = detector.check(info(text), UserHistory())
        assert verdict is not None and verdict.severity == Severity.HIGH, text
        assert verdict.reason.startswith("banned link (quoted: in code or defanged): ")
        assert "bad[.]github[.]io" in verdict.reason and verdict.reason.endswith("(moderator)")
    assert detector.check(info("https://bad.github.io/other"), UserHistory()) is None
    assert detector.check(info("nothing here"), UserHistory()) is None


async def test_ban_flagged_scans_bans_malicious_results_not_yet_covered(db):
    rows = [
        ("https://evil.com/a", 14, 0),  # malicious
        ("https://sub.evil.com/b", 20, 0),  # covered by the first
        ("https://bad.github.io/x", 8, 4),  # shared hosting: the URL only
        ("https://sus.com/", 1, 12),  # flagged, but too few say "malicious"
        ("https://ok.com/", 0, 1),  # clean
    ]
    for url, malicious, suspicious in rows:
        await db.execute(
            "INSERT INTO link_scans (url, malicious, suspicious, harmless, undetected, "
            "checked_at) VALUES (?, ?, ?, 80, 0, '2026-01-01T00:00:00+00:00')",
            (url, malicious, suspicious),
        )
    bans = LinkBans()
    assert await ban_flagged_scans(db, bans, threshold=10, min_malicious=2) == 2
    got = {(b.url, b.origin, b.host_wide) for b in bans.list()}
    assert got == {
        ("https://evil.com/a", "virustotal 14/94", True),
        ("https://bad.github.io/x", "virustotal 12/92", False),
    }
    assert await ban_flagged_scans(db, bans, threshold=10, min_malicious=2) == 0
