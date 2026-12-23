from datetime import UTC, datetime

import pytest

from vezina.moderation.detectors import MessageInfo, Severity, UserHistory
from vezina.moderation.linkbans import (
    SHARED_HOSTS,
    URL_FORM_KV_KEY,
    BannedLinkDetector,
    LinkBans,
    ban_flagged_scans,
    mentioned_hosts,
    normalise_target,
    renormalise_stored_urls,
    site_url,
)
from vezina.moderation.unmask import URL_FORM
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


async def test_a_sites_allow_never_covers_shared_hosting_under_it(db):
    bans = LinkBans()
    await bans.add(db, "https://googleapis.com/x", source="moderator", host_wide=False)
    await bans.add(db, "https://storage.googleapis.com/b/bad", source="virustotal", score="9/94")
    assert await bans.remove(db, "googleapis.com", by=7) == 2
    assert bans.allowed("https://googleapis.com/y") and bans.allowed("https://www.googleapis.com/")
    # the shared host's unbanned link is allowed by itself, its other links aren't
    assert bans.allowed("https://storage.googleapis.com/b/bad")
    assert not bans.allowed("https://storage.googleapis.com/b/other")
    ban = await bans.add(db, "https://storage.googleapis.com/b/other", source="virustotal")
    assert ban is not None and not ban.host_wide
    assert {(a.target, a.host_wide) for a in bans.list_allowed()} == {
        ("googleapis.com", True),
        ("https://storage.googleapis.com/b/bad", False),
    }


async def test_a_moderator_ban_on_shared_hosting_keeps_the_parent_sites_allow(db):
    bans = LinkBans()
    await bans.add(db, "https://googleapis.com/x", source="moderator")
    await bans.remove(db, "googleapis.com")
    await bans.add(db, "https://storage.googleapis.com/b/bad", source="moderator")
    assert bans.allowed("https://googleapis.com/y")


async def test_a_virustotal_root_ban_is_link_only_on_a_site_with_an_allowed_link(db):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/good", source="moderator", host_wide=False)
    await bans.remove(db, "https://evil.com/good")
    ban = await bans.add(db, "https://evil.com/", source="virustotal", score="14/94")
    assert ban is not None and not ban.host_wide
    assert bans.find(["https://evil.com/good"]) is None
    assert bans.find(["https://evil.com/"]) is ban
    # a moderator's whole-site ban still overrides the allow
    ban = await bans.add(db, "https://evil.com/", source="moderator", host_wide=True)
    assert ban is not None and ban.host_wide and bans.list_allowed() == []


async def test_load_keeps_a_virustotal_root_ban_link_only_beside_an_allowed_link(db):
    await db.execute(
        "INSERT INTO link_bans (url, host, source, score, banned_by, banned_at, host_wide) "
        "VALUES ('https://evil.com/', 'evil.com', 'virustotal', NULL, NULL, '2026-01-01', 1)"
    )
    await db.execute(
        "INSERT INTO link_allows (url, host, host_wide, allowed_by, allowed_at) "
        "VALUES ('https://cdn.evil.com/ok', 'cdn.evil.com', 0, NULL, '2026-01-01')"
    )
    bans = LinkBans()
    await bans.load(db)
    (ban,) = bans.list()
    assert not ban.host_wide and bans.find(["https://cdn.evil.com/ok"]) is None


@pytest.mark.parametrize(
    "text",
    [
        "https://web.archive.org/web/*/https://evil.com/*",
        "https://web.archive.org/web/2020*/https://evil.com/x*",
    ],
)
async def test_detector_does_not_quarantine_a_banned_link_inside_an_archive_link(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="moderator")
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is None or verdict.severity is not Severity.SECURITY


@pytest.mark.parametrize(
    "text",
    [
        "https://evil.com/x?hxxp",
        "[hxxp](https://evil.com/x)",
        "\\`https://evil.com/x\\`",
        "__https://evil.com/x__@google.com",
    ],
)
async def test_detector_quarantines_a_clickable_link_despite_decoys(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="moderator")
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is not None and verdict.severity is Severity.SECURITY, text


async def test_a_parent_sites_ban_never_covers_shared_hosting_under_it(db):
    bans = LinkBans()
    ban = await bans.add(db, "https://googleapis.com/", source="moderator")
    assert ban is not None and ban.host_wide and not bans.is_shared("googleapis.com")
    assert bans.match(["https://evil.googleapis.com/x"]) == ban
    assert bans.match(["https://storage.googleapis.com/b/anything"]) is None
    assert bans.match([], ["storage.googleapis.com"]) is None
    on_shared = await bans.add(db, "https://storage.googleapis.com/b/bad", source="moderator")
    assert bans.match(["https://storage.googleapis.com/b/bad"]) == on_shared


@pytest.mark.parametrize(
    "text",
    [
        "https://www.google.com/url?q=https://evil.com/login",
        "https://good.com/out?to=https%3A%2F%2Fevil.com%2Flogin",
    ],
)
async def test_detector_catches_a_banned_link_behind_a_redirect_as_high(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/login", source="virustotal", score="14/94")
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is not None and verdict.severity is Severity.HIGH, text
    assert verdict.reason.startswith("banned link (inside another link): "), text
    assert bans.find_in_text(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "https://evil.com/x/../payload",
        "https://evil.com/./payload",
        "https://evil.com/%2e/payload",
        "https://evil.com/x/%2E%2E/payload",
    ],
)
async def test_detector_resolves_dot_segments_before_matching_a_link_ban(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/payload", source="moderator", host_wide=False)
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is not None and verdict.severity == Severity.SECURITY, text


@pytest.mark.parametrize(
    "text",
    [
        "https://nhl.com\x85@evil.com/",  # NEL: no whitespace to Discord's client
        "https://evil.com\ufeff.youtube.com",  # U+FEFF: whitespace to it
        "https://evil.com\\@nhl.com",  # a browser reads "\" as "/"
        "https://nhl.com\\@evil.com",  # read with the escape dropped
    ],
)
async def test_detector_checks_every_host_a_link_may_open(db, text):
    bans = LinkBans()
    await bans.add(db, "https://evil.com/", source="moderator")
    verdict = BannedLinkDetector(bans).check(info(text), UserHistory())
    assert verdict is not None and verdict.severity == Severity.SECURITY, text


# --- stored links rewritten in today's form (renormalise_stored_urls) ----------

T0 = "2026-01-01T00:00:00+00:00"
T1 = "2026-02-01T00:00:00+00:00"


async def stored_ban(db, url, host, source="virustotal", at=T0, host_wide=False, score="14/94"):
    await db.execute(
        "INSERT INTO link_bans (url, host, source, score, banned_by, banned_at, host_wide) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (url, host, source, score if source == "virustotal" else None, None, at, host_wide),
    )


async def stored_allow(db, url, host, at=T0, host_wide=False):
    await db.execute(
        "INSERT INTO link_allows (url, host, host_wide, allowed_by, allowed_at) "
        "VALUES (?, ?, ?, 7, ?)",
        (url, host, host_wide, at),
    )


async def stored_scan(db, url, malicious, at=T0):
    await db.execute(
        "INSERT INTO link_scans (url, malicious, suspicious, harmless, undetected, checked_at) "
        "VALUES (?, ?, 0, 80, 0, ?)",
        (url, malicious, at),
    )


async def stored_check(db, url, created, attempts, next_try, member, messages):
    await db.execute(
        "INSERT INTO link_checks_pending (url, created_at, attempts, next_try_at, charge_member) "
        "VALUES (?, ?, ?, ?, ?)",
        (url, created, attempts, next_try, member),
    )
    await db.executemany(
        "INSERT INTO link_check_posts (url, guild_id, channel_id, message_id, author_id, "
        "posted_at, staff) VALUES (?, 1, 2, ?, ?, ?, 0)",
        [(url, message, member, created) for message in messages],
    )


async def rows(db, sql):
    return [tuple(r) for r in await db.fetchall(sql)]


async def test_load_rewrites_old_form_bans_so_they_match_again(db):
    await stored_ban(db, "https://files.example/abc/./malware.zip", "files.example")
    await stored_ban(
        db,
        "https://cdn.discordapp.com/attachments/1/2/a.exe?ex=1&is=2&hm=3",
        "cdn.discordapp.com",
    )
    await stored_allow(db, "https://ok.example/x/../fine", "ok.example")
    bans = LinkBans()
    await bans.load(db)
    assert bans.find_in_text("get https://files.example/abc/malware.zip") is not None
    repost = "https://cdn.discordapp.com/attachments/1/2/a.exe?ex=9&is=8&hm=7"
    assert bans.find_in_text(repost) is not None  # another signature, the same file
    assert bans.allowed("https://ok.example/fine")
    assert await rows(db, "SELECT url, host FROM link_bans ORDER BY url") == [
        ("https://cdn.discordapp.com/attachments/1/2/a.exe", "cdn.discordapp.com"),
        ("https://files.example/abc/malware.zip", "files.example"),
    ]
    assert await rows(db, "SELECT url FROM link_allows") == [("https://ok.example/fine",)]


async def test_merged_bans_keep_the_whole_site_one_then_a_moderator_s_then_the_oldest(db):
    await stored_ban(db, "https://a.example/x/../p", "a.example", at=T0)
    await stored_ban(db, "https://a.example/p", "a.example", source="moderator", at=T1)
    await stored_ban(db, "https://b.example/./q", "b.example", at=T0)
    await stored_ban(db, "https://b.example/q", "b.example", at=T1, host_wide=True)
    await stored_ban(db, "https://c.example/./r", "c.example", at=T0, score="20/94")
    await stored_ban(db, "https://c.example/r", "c.example", at=T1, score="11/94")
    assert await renormalise_stored_urls(db) == 3
    assert await rows(
        db, "SELECT url, source, score, banned_at, host_wide FROM link_bans ORDER BY url"
    ) == [
        ("https://a.example/p", "moderator", None, T1, 0),
        ("https://b.example/q", "virustotal", "14/94", T1, 1),
        ("https://c.example/r", "virustotal", "20/94", T0, 0),
    ]


async def test_merged_allows_and_scans_keep_the_stronger_row(db):
    await stored_allow(db, "https://evil.com/./", "evil.com", at=T0)
    await stored_allow(db, "https://evil.com/", "evil.com", at=T1, host_wide=True)
    await stored_allow(db, "https://ok.example/./a", "ok.example", at=T1)
    await stored_allow(db, "https://ok.example/a", "ok.example", at=T0)
    await stored_scan(db, "https://x.example/./a", 14, at=T0)
    await stored_scan(db, "https://x.example/a", 0, at=T1)  # newer but clean
    await stored_scan(db, "https://y.example/./a", 0, at=T0)
    await stored_scan(db, "https://y.example/a", 0, at=T1)
    assert await renormalise_stored_urls(db) == 4
    assert await rows(db, "SELECT url, host_wide, allowed_at FROM link_allows ORDER BY url") == [
        ("https://evil.com/", 1, T1),
        ("https://ok.example/a", 0, T0),
    ]
    assert await rows(db, "SELECT url, malicious, checked_at FROM link_scans ORDER BY url") == [
        ("https://x.example/a", 14, T0),
        ("https://y.example/a", 0, T1),
    ]


async def test_merged_deferred_checks_keep_every_post(db):
    later = "2026-01-03T00:00:00+00:00"
    await stored_check(db, "https://evil.com/./a", T0, 3, later, 5, [10, 11])
    await stored_check(db, "https://evil.com/a", T1, 1, T1, 6, [11, 12])
    await stored_check(db, "https://other.example/a", T0, 0, T0, 5, [13])
    assert await renormalise_stored_urls(db) == 1
    assert await rows(
        db,
        "SELECT url, created_at, attempts, next_try_at, charge_member "
        "FROM link_checks_pending ORDER BY url",
    ) == [
        ("https://evil.com/a", T0, 1, later, 5),
        ("https://other.example/a", T0, 0, T0, 5),
    ]
    assert await rows(db, "SELECT url, message_id FROM link_check_posts ORDER BY message_id") == [
        ("https://evil.com/a", 10),
        ("https://evil.com/a", 11),
        ("https://evil.com/a", 12),
        ("https://other.example/a", 13),
    ]


async def test_merged_deferred_checks_keep_the_newest_signed_link(db):
    file = "https://cdn.discordapp.com/attachments/1/2/a.exe"
    await stored_check(db, "https://cdn.discordapp.com/attachments/1/./2/a.exe", T0, 0, T0, 5, [])
    await stored_check(db, file, T1, 0, T1, 5, [])
    await stored_check(db, "https://cdn.discordapp.com/attachments/1/2/./a.exe", T1, 0, T1, 5, [])
    await db.execute("UPDATE link_checks_pending SET signed_url = url || '?ex=1&is=2&hm=3'")
    await db.execute(
        "UPDATE link_checks_pending SET signed_url = ? WHERE url = ?", (f"{file}?ex=9", file)
    )
    await db.execute(
        "UPDATE link_checks_pending SET signed_url = NULL WHERE url LIKE '%/2/./a.exe'"
    )
    assert await renormalise_stored_urls(db) == 2
    assert await rows(db, "SELECT url, signed_url FROM link_checks_pending") == [
        (file, f"{file}?ex=9")
    ]


async def test_stored_links_are_rewritten_once_per_url_form(db):
    await stored_ban(db, "https://evil.com/./a", "evil.com")
    assert await renormalise_stored_urls(db) == 1
    assert await db.kv_get(URL_FORM_KV_KEY) == str(URL_FORM)
    assert await renormalise_stored_urls(db) == 0
    await stored_ban(db, "https://late.example/./a", "late.example")
    assert await renormalise_stored_urls(db) == 0  # this form's rewrite is done
    await db.kv_set(URL_FORM_KV_KEY, str(URL_FORM - 1))
    assert await renormalise_stored_urls(db) == 1
    assert await rows(db, "SELECT url FROM link_bans ORDER BY url") == [
        ("https://evil.com/a",),
        ("https://late.example/a",),
    ]


async def test_a_failed_rewrite_leaves_every_row_and_still_loads(db, monkeypatch, caplog):
    import vezina.moderation.linkbans as linkbans

    await stored_ban(db, "https://evil.com/./a", "evil.com", source="moderator", host_wide=True)

    async def broken(db):
        raise RuntimeError("boom")

    monkeypatch.setattr(linkbans, "_renormalise_link_scans", broken)
    bans = LinkBans()
    await bans.load(db)
    assert "rewriting stored links" in caplog.text
    assert await rows(db, "SELECT url FROM link_bans") == [("https://evil.com/./a",)]
    assert await db.kv_get(URL_FORM_KV_KEY) is None
    assert bans.find(["https://evil.com/other"]) is not None  # host-wide: still loaded
