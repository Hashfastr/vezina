from datetime import UTC, datetime

import pytest

from vezina.moderation.detectors import MessageInfo, Severity, UserHistory
from vezina.moderation.linkbans import (
    SHARED_HOSTS,
    BannedLinkDetector,
    LinkBans,
    ban_flagged_scans,
    clickable_link_urls,
    mentioned_hosts,
    normalise_target,
    site_url,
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
    ban = await bans.add(db, "https://evil.com/login", source="moderator")
    assert ban is not None and ban.host_wide and ban.host == "evil.com"
    assert bans.match(["https://evil.com/other"]) == ban
    assert bans.match(["https://cdn.evil.com/x"]) == ban
    assert bans.match([], ["shop.evil.com"]) == ban
    assert bans.match(["https://notevil.com/login", "https://evil.com.example/"]) is None


async def test_a_virustotal_ban_is_the_link_only_unless_it_is_the_site_root(db):
    bans = LinkBans()
    ban = await bans.add(db, "https://evil.com/login", source="virustotal", score="14/94")
    assert ban is not None and not ban.host_wide
    assert bans.match(["https://evil.com/login"]) == ban
    assert bans.match(["https://evil.com/other", "https://evil.com/login?a=1"]) is None
    root = await bans.add(db, "https://bad.com/", source="virustotal", score="14/94")
    assert root is not None and root.host_wide
    assert bans.match(["https://cdn.bad.com/x"]) == root
    shared = await bans.add(db, "https://mediafire.com/", source="virustotal")
    assert shared is not None and not shared.host_wide  # shared hosting: never a whole site


async def test_host_wide_can_be_forced_either_way(db):
    bans = LinkBans()
    one = await bans.add(db, "https://evil.com/x", source="moderator", host_wide=False)
    assert one is not None and not one.host_wide
    assert bans.match(["https://evil.com/y"]) is None
    wide = await bans.add(db, "https://evil.com/x", source="moderator", host_wide=True)
    assert wide is not None and wide.host_wide  # the link-only ban is widened
    assert bans.match(["https://evil.com/y"]) == wide and len(bans.list()) == 1
    shared = await bans.add(db, "https://bad.github.io/x", source="moderator", host_wide=True)
    assert shared is not None and not shared.host_wide


@pytest.mark.parametrize(
    "host",
    [
        "mediafire.com",
        "mega.nz",
        "gitlab.com",
        "archive.org",
        "pastebin.com",
        "files.catbox.moe",
        "rb.gy",
        "t.me",
        "medium.com",
        "webflow.io",
    ],
)
async def test_file_hosts_pastes_site_builders_and_shorteners_are_shared(db, host):
    bans = LinkBans()
    assert bans.is_shared(host) and bans.is_shared("user." + host)
    ban = await bans.add(db, f"https://{host}/file/abc", source="moderator")
    assert ban is not None and not ban.host_wide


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
    await LinkBans().add(db, "https://evil.com/", source="virustotal", score="14/94")
    bans = LinkBans()
    await bans.load(db)
    (ban,) = bans.list()
    assert (ban.url, ban.source, ban.score, ban.host_wide) == (
        "https://evil.com/",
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
    await bans.add(db, "https://evil.com/x", source="moderator")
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
        "free nitro <https://evil.com/claim>",  # no embed
        "free nitro [claim here](https://evil.com/claim)",  # masked
        "free nitro https://login.evil.com/",
    ],
)
async def test_detector_catches_obfuscated_forms(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="virustotal", score="14/94")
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
        ("https://evil.com/", 14, 0),  # malicious: the site's root, so all of it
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
        ("https://evil.com/", "virustotal 14/94", True),
        ("https://bad.github.io/x", "virustotal 12/92", False),
    }
    assert await ban_flagged_scans(db, bans, threshold=10, min_malicious=2) == 0


async def test_detector_gives_a_bare_mention_high_never_security(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="virustotal", score="14/94")
    detector = BannedLinkDetector(bans)
    for text in (
        "evil.com is down again",
        "free nitro evil\u3002com",  # ideographic dot
        "go to evil.com/claim",  # no scheme: Discord doesn't link it
        "www.evil.com",
    ):
        verdict = detector.check(info(text), UserHistory())
        assert verdict is not None and verdict.severity == Severity.HIGH, text
        assert verdict.reason.startswith("banned link (named, not a clickable link): "), text


async def test_detector_ignores_a_banned_host_inside_another_urls_path_or_query(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="moderator")
    detector = BannedLinkDetector(bans)
    for text in (
        "https://good.com/?url=evil.com",
        "https://web.archive.org/web/2020/evil.com",
        "good.com/redirect?to=evil.com",
    ):
        assert detector.check(info(text), UserHistory()) is None, text


def test_clickable_link_urls_need_a_scheme_outside_code():
    text = (
        "a https://a.com/x b <https://b.com/y> [c](https://c.com/z) d.com/w www.e.com "
        "`https://f.com/` hxxps://g.com/"
    )
    assert clickable_link_urls(text) == ["https://a.com/x", "https://b.com/y", "https://c.com/z"]


def test_mentioned_hosts_skip_words_holding_a_url():
    assert "evil.com" in mentioned_hosts("evil.com is down, see https://status.com/?q=other.com")
    assert "other.com" not in mentioned_hosts("see https://status.com/?q=other.com")
    assert mentioned_hosts("no hosts here") == frozenset()


async def test_remove_allows_the_link_so_virustotal_does_not_ban_it_again(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="virustotal", score="14/94")
    assert await bans.remove(db, "https://evil.com/x", by=7) == 1
    assert bans.allowed("https://evil.com/x") and not bans.allowed("https://evil.com/y")
    assert await bans.add(db, "https://evil.com/x", source="virustotal") is None
    assert await bans.add(db, "https://evil.com/y", source="virustotal") is not None
    (allow,) = bans.list_allowed()
    assert (allow.target, allow.host_wide, allow.allowed_by) == ("https://evil.com/x", False, 7)


async def test_removing_a_site_allows_it_and_its_subdomains(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="moderator")
    assert await bans.remove(db, "evil[.]com") == 1
    assert bans.allowed("https://evil.com/other") and bans.allowed("https://a.www.evil.com/")
    assert not bans.allowed("https://notevil.com/")
    assert await bans.add(db, "https://a.evil.com/", source="virustotal") is None
    (allow,) = bans.list_allowed()
    assert (allow.target, allow.host_wide) == ("evil.com", True)


async def test_removing_nothing_allows_nothing(db):
    bans = LinkBans()
    assert await bans.remove(db, "evil.com") == 0
    assert bans.list_allowed() == [] and not bans.allowed("https://evil.com/")


async def test_allows_are_stored_and_loaded(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="moderator")
    await bans.remove(db, "evil.com", by=7)
    again = LinkBans()
    await again.load(db)
    assert again.allowed("https://evil.com/y")
    assert [a.target for a in again.list_allowed()] == ["evil.com"]


async def test_a_moderator_ban_clears_the_allow_entries_it_contradicts(db):
    bans = LinkBans()
    for url in ("https://evil.com/x", "https://evil.com/y", "https://other.com/z"):
        await bans.add(db, url, source="moderator", host_wide=False)
        await bans.remove(db, url)
    await bans.add(db, "https://evil.com/", source="moderator")  # the whole site
    assert [a.url for a in bans.list_allowed()] == ["https://other.com/z"]
    rows = await db.fetchall("SELECT url FROM link_allows")
    assert [r["url"] for r in rows] == ["https://other.com/z"]
    assert await bans.add(db, "https://other.com/z", source="moderator") is not None
    assert bans.list_allowed() == []


async def test_a_moderator_link_ban_clears_its_sites_allow(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="moderator")
    await bans.remove(db, "evil.com")
    ban = await bans.add(db, "https://evil.com/y", source="moderator", host_wide=False)
    assert ban is not None and not bans.allowed("https://evil.com/z")


@pytest.mark.parametrize("quote", ["'", '"', "`", "(", "](y)"])
async def test_detector_reads_the_host_after_userinfo_as_clickable(db, quote):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="virustotal", score="14/94")
    text = f"https://www.google.com{quote}@evil.com/"
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is not None and verdict.severity == Severity.SECURITY, text


async def test_detector_folds_homographs_of_a_banned_host(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/x", source="moderator")
    detector = BannedLinkDetector(bans)
    verdict = detector.check(info("https://\u0435vil.com/login"), UserHistory())  # Cyrillic e
    assert verdict is not None and verdict.severity == Severity.SECURITY
    verdict = detector.check(info("\u0435vil.com/x"), UserHistory())
    assert verdict is not None and verdict.severity == Severity.HIGH
    assert detector.check(info("https://\u0435vil.org/login"), UserHistory()) is None


async def test_load_holds_stored_bans_to_todays_whole_site_rules(db):
    rows = [
        ("https://evil.com/file", "evil.com", "virustotal", 1),  # not the root: link only
        ("https://bad.com/", "bad.com", "virustotal", 0),  # the root: whole site
        ("https://mine.com/x", "mine.com", "moderator", 0),  # a moderator's choice stands
        ("https://theirs.com/x", "theirs.com", "moderator", 1),
        ("https://example.org/x", "example.org", "moderator", 1),  # now shared hosting
    ]
    await db.executemany(
        "INSERT INTO link_bans (url, host, source, score, banned_by, banned_at, host_wide) "
        "VALUES (?, ?, ?, NULL, NULL, '2026-01-01', ?)",
        rows,
    )
    bans = LinkBans(skip_domains=["example.org"])
    await bans.load(db)
    expected = {
        "https://evil.com/file": False,
        "https://bad.com/": True,
        "https://mine.com/x": False,
        "https://theirs.com/x": True,
        "https://example.org/x": False,
    }
    assert {b.url: b.host_wide for b in bans.list()} == expected
    stored = await db.fetchall("SELECT url, host_wide FROM link_bans")
    assert {r["url"]: bool(r["host_wide"]) for r in stored} == expected
    assert bans.match(["https://evil.com/other"]) is None
    assert bans.match(["https://cdn.bad.com/"]) is not None


async def test_removing_a_shared_host_allows_only_the_banned_links_on_it(db):
    bans = LinkBans()
    await bans.add(db, "https://bit.ly/abc", source="virustotal", score="14/94")
    await scan(db, "https://bit.ly/abc")
    await scan(db, "https://bit.ly/other")
    assert await bans.remove(db, "bit.ly", by=7) == 1
    assert bans.allowed("https://bit.ly/abc") and not bans.allowed("https://bit.ly/other")
    (allow,) = bans.list_allowed()
    assert (allow.target, allow.host_wide, allow.allowed_by) == ("https://bit.ly/abc", False, 7)
    assert await scanned(db) == {"https://bit.ly/other"}
    assert await bans.add(db, "https://bit.ly/other", source="virustotal") is not None


async def test_an_ipv6_link_can_be_banned(db):
    assert normalise_target("https://[2001:db8::1]/x") == (
        "https://[2001:db8::1]/x",
        "2001:db8::1",
    )
    assert normalise_target("[2001:DB8:0::1]") == (None, "2001:db8::1")
    assert site_url("2001:db8::1") == "https://[2001:db8::1]/"
    bans = LinkBans()
    ban = await bans.add(db, site_url("2001:db8::1"), source="moderator")
    assert ban is not None and ban.host_wide
    verdict = BannedLinkDetector(bans).check(info("https://[2001:db8::1]/y"), UserHistory())
    assert verdict is not None and verdict.severity == Severity.SECURITY
    assert bans.match(["https://[2001:db8::2]/y"]) is None
