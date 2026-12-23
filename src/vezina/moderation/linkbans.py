"""Banned links: links known to be malicious, so they are acted on at once
and never looked up on VirusTotal again.

A ban comes from VirusTotal (a link it flagged) or from a moderator
(`/linkban add`). Each is stored in `link_bans` under the URL as
`vezina.moderation.unmask.extract_urls` writes it. A ban may also cover the
URL's whole host and its subdomains (`host_wide`): a moderator's does unless
they ask for the link only (`whole_site`), VirusTotal's only when it flagged
the site's root (one bad file says little about the rest of a site) and no
moderator allowed a link on the site (or a subdomain). Shared
hosting (SHARED_HOSTS, VirusTotal's SKIP_DOMAINS, `[virustotal]
skip_domains`, and their subdomains), where anyone can publish, is never
banned as a whole, nor covered by a whole-site ban on a parent domain
(googleapis.com banned leaves storage.googleapis.com to its URL bans). A
leading "www." is dropped from the host, so a ban on www.evil.com covers
evil.com too. `load` holds stored bans to these rules
(VirusTotal's to today's, a moderator's choice unless the host became
shared), after rewriting stored links as `extract_urls` writes them now
(`renormalise_stored_urls`, once per `unmask.URL_FORM`).

`LinkBans` keeps every ban in memory (loaded once, `load`), so `find` is a
dict lookup per URL plus a set lookup per host label: cheap enough for
on_message. `remove` also drops the `link_scans` rows of what it unbans and
records it in `link_allows`: an allowed link (`allowed`) is never banned by
VirusTotal again, until a moderator bans it (`add` drops the allow entry). A
whole-site allow never covers shared hosting, under it or not (googleapis.com
allowed leaves storage.googleapis.com checked): there only the URLs unbanned
are allowed.
`ban_flagged_scans` turns the malicious results `link_scans` already holds
into bans (at startup: results from before bans existed).

`BannedLinkDetector` is the moderation detector: a banned link posted where
it can be clicked (with its scheme, outside code, not defanged) is SECURITY;
quoted (in code or defanged) or only named ("evil.com", no scheme), HIGH. A
banned link nested in a posted one (an open redirect's destination, an
archived copy: `virustotal.nested_urls`) is HIGH too, as VirusTotal's verdict
on it would be. A host only inside another URL's path or query (no scheme) is
no mention of it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import urlsplit

from vezina.db import Database, Row, utcnow
from vezina.moderation.clickable import clickable_text, clickable_urls, refang
from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    domain_matches,
)
from vezina.moderation.unmask import URL_FORM, extract_hostnames, extract_urls, renormalise_url
from vezina.moderation.virustotal import SKIP_DOMAINS, Score, host_of, with_nested_urls
from vezina.services.defang import defang_url

log = logging.getLogger(__name__)

type BanSource = Literal["virustotal", "moderator"]

# Hosting where anyone can publish under the host (pages, files, pastes, site
# builders, short links, Discord's CDN): a ban there covers the exact URL only.
# Subdomains included.
SHARED_HOSTS = frozenset(
    {
        "github.io",
        "githubusercontent.com",
        "pages.dev",
        "workers.dev",
        "vercel.app",
        "netlify.app",
        "web.app",
        "firebaseapp.com",
        "appspot.com",
        "herokuapp.com",
        "glitch.me",
        "repl.co",
        "blogspot.com",
        "wordpress.com",
        "wixsite.com",
        "weebly.com",
        "squarespace.com",
        "sites.google.com",
        "docs.google.com",
        "drive.google.com",
        "forms.gle",
        "storage.googleapis.com",
        "dropbox.com",
        "dropboxusercontent.com",
        "onedrive.live.com",
        "1drv.ms",
        "sharepoint.com",
        "s3.amazonaws.com",
        "amazonaws.com",
        "cloudfront.net",
        "azurewebsites.net",
        "blob.core.windows.net",
        "notion.site",
        "canva.site",
        "mediafire.com",
        "mega.nz",
        "mega.io",
        "gitlab.com",
        "gitlab.io",
        "bitbucket.org",
        "sourceforge.net",
        "archive.org",
        "pastebin.com",
        "hastebin.com",
        "ghostbin.com",
        "gofile.io",
        "catbox.moe",
        "litter.catbox.moe",
        "files.catbox.moe",
        "prnt.sc",
        "imgbb.com",
        "ibb.co",
        "postimg.cc",
        "wetransfer.com",
        "we.tl",
        "transfer.sh",
        "anonfiles.com",
        "workupload.com",
        "000webhostapp.com",
        "wixstudio.io",
        "framer.website",
        "webflow.io",
        "carrd.co",
        "godaddysites.com",
        "square.site",
        "jimdosite.com",
        "site123.me",
        "tumblr.com",
        "medium.com",
        "substack.com",
        "telegra.ph",
        "t.me",
        "linktr.ee",
        "beacons.ai",
        "bit.ly",
        "t.co",
        "tinyurl.com",
        "is.gd",
        "cutt.ly",
        "rebrand.ly",
        "rb.gy",
        "shorturl.at",
        "tiny.cc",
        "ow.ly",
        "t.ly",
        "buff.ly",
        "goo.gl",
        "lnkd.in",
        "v.gd",
        "bit.do",
        "s.id",
        "qrco.de",
        "discord.com",
        "discord.gg",
        "discordapp.com",
        "discordapp.net",
        "cdn.discordapp.com",
        "media.discordapp.net",
        "github.com",
    }
)


@dataclass(frozen=True)
class Ban:
    """One row of `link_bans`."""

    url: str
    host: str
    source: BanSource
    score: str | None  # VirusTotal's "14/94"
    banned_by: int | None
    banned_at: str
    host_wide: bool

    @property
    def target(self) -> str:
        """What is banned: the URL, or the host for a host-wide ban."""
        return self.host if self.host_wide else self.url

    @property
    def label(self) -> str:
        """`target` defanged, "(whole site)" for a host-wide ban."""
        return defang_url(self.target) + (" (whole site)" if self.host_wide else "")

    @property
    def origin(self) -> str:
        """ "virustotal 14/94", "moderator"."""
        return f"{self.source} {self.score}" if self.score else self.source


@dataclass(frozen=True)
class Allow:
    """One row of `link_allows`: a link (or site) a moderator unbanned."""

    url: str
    host: str
    host_wide: bool
    allowed_by: int | None
    allowed_at: str

    @property
    def target(self) -> str:
        """What is allowed: the URL, or the host for a whole site."""
        return self.host if self.host_wide else self.url


def is_site_root(url: str) -> bool:
    """Whether `url` (as `extract_urls` writes it) is a site's front page:
    no path, no query."""
    parts = urlsplit(url)
    return parts.path in ("", "/") and not parts.query


def site_url(host: str) -> str:
    """The root URL of `host` (as `host_of` gives it): "https://evil.com/",
    "https://[2001:db8::1]/"."""
    return f"https://[{host}]/" if ":" in host else f"https://{host}/"


def ban_host(host: str) -> str:
    """The host a ban is stored under: lowercased, no trailing dot or "www."."""
    host = host.casefold().rstrip(".")
    return host.removeprefix("www.") if host.count(".") > 1 else host


def normalise_target(target: str) -> tuple[str | None, str | None]:
    """(url, host) for what a moderator typed, defanged or not (as /linkban
    list shows it): url is None for a bare host or a site's root ("evil.com",
    "https://evil.com/"); host is None when nothing link-like was typed."""
    target = refang(target.strip().strip("`"))
    urls = extract_urls(target) or extract_urls("https://" + target)
    if not urls:
        return None, None
    url = urls[0]
    host = host_of(url)
    if not host or ("." not in host and ":" not in host):  # ":": an IPv6 address
        return None, None
    if is_site_root(url):
        return None, ban_host(host)
    return url, ban_host(host)


def _url_hosts(url: str) -> Iterable[str]:
    """The host of `url` and, for an IDNA (`xn--`) one, its Unicode and
    confusable-folded forms (`extract_hostnames`): a homograph (evil.com
    spelt with a Cyrillic e) is read as evil.com."""
    host = host_of(url)
    if not host:
        return ()
    if "xn--" not in host:
        return (host,)
    return (host, *extract_hostnames(host))


def mentioned_hosts(text: str) -> frozenset[str]:
    """Hosts written bare ("evil.com is down") in `text`, as
    `extract_hostnames` gives them: none from a word holding a URL, so a host
    only in another URL's path or query ("https://a.com/?to=evil.com") isn't
    one."""
    if not extract_hostnames(text):
        return frozenset()
    return extract_hostnames(" ".join(w for w in text.split() if not extract_urls(w)))


class LinkBans:
    """Every banned and allowed link, in memory; the database is written first."""

    def __init__(self, *, skip_domains: Iterable[str] = ()) -> None:
        self._shared = SHARED_HOSTS | SKIP_DOMAINS | frozenset(skip_domains)
        self._by_url: dict[str, Ban] = {}
        self._hosts: dict[str, Ban] = {}  # host-wide bans by host (the first one)
        self._allows: dict[str, Allow] = {}  # by url ("https://host/" for a whole site)

    def is_shared(self, host: str) -> bool:
        """Whether `host` is shared hosting: never banned as a whole."""
        return domain_matches(ban_host(host), self._shared) is not None

    def _index(self, ban: Ban) -> None:
        self._by_url[ban.url] = ban
        if ban.host_wide:
            self._hosts.setdefault(ban.host, ban)

    def _reindex_hosts(self) -> None:
        self._hosts = {}
        for ban in self._by_url.values():
            if ban.host_wide:
                self._hosts.setdefault(ban.host, ban)

    async def load(self, db: Database) -> None:
        try:
            await renormalise_stored_urls(db)
        except Exception:  # retried at the next start; the bans still load
            log.exception("rewriting stored links in today's form failed")
        rows = await db.fetchall(
            "SELECT url, host, host_wide, allowed_by, allowed_at FROM link_allows"
        )
        self._allows = {
            row["url"]: Allow(
                row["url"],
                row["host"],
                bool(row["host_wide"]),
                row["allowed_by"],
                row["allowed_at"],
            )
            for row in rows
        }
        rows = await db.fetchall(
            "SELECT url, host, source, score, banned_by, banned_at, host_wide FROM link_bans "
            "ORDER BY banned_at"
        )
        self._by_url, self._hosts = {}, {}
        changed: list[Ban] = []
        for row in rows:
            ban = Ban(
                row["url"],
                row["host"],
                row["source"],
                row["score"],
                row["banned_by"],
                row["banned_at"],
                bool(row["host_wide"]),
            )
            # today's rules (allows loaded first): VirusTotal's whole-site bans
            # are for a site's root where no link is allowed; a moderator's
            # choice stands; shared hosts are never whole
            stored = None if ban.source == "virustotal" else ban.host_wide
            wide = self._host_wide(ban.url, ban.host, ban.source, stored)
            if wide != ban.host_wide:
                log.info(
                    "banned link %s (%s): whole site %s -> %s",
                    defang_url(ban.url),
                    ban.origin,
                    ban.host_wide,
                    wide,
                )
                ban = replace(ban, host_wide=wide)
                changed.append(ban)
            self._index(ban)
        if changed:
            await db.executemany(
                "UPDATE link_bans SET host_wide = ? WHERE url = ?",
                [(ban.host_wide, ban.url) for ban in changed],
            )
        log.info(
            "loaded %d banned link(s), %d host-wide; %d allowed",
            len(self._by_url),
            len(self._hosts),
            len(self._allows),
        )

    def match_host(self, host: str) -> Ban | None:
        """The host-wide ban covering `host` (or a parent domain of it); none
        on shared hosting: a ban on googleapis.com leaves storage.googleapis.com
        to its URL bans, like a whole-site allow (`allowed_entry`)."""
        if not self._hosts:
            return None
        labels = ban_host(host).split(".")
        for i in range(max(1, len(labels) - 1)):  # an IPv6 address is one "label"
            if (ban := self._hosts.get(".".join(labels[i:]))) is not None:
                return None if self.is_shared(host) else ban
        return None

    def find(self, urls: Iterable[str], hosts: Iterable[str] = ()) -> Ban | None:
        """The first ban covering one of `urls` (as `extract_urls` writes them)
        or `hosts` (bare hosts, as `extract_hostnames` gives them)."""
        for url in urls:
            if (ban := self._by_url.get(url)) is not None:
                return ban
            for host in _url_hosts(url):
                if (ban := self.match_host(host)) is not None:
                    return ban
        for host in hosts:
            if (ban := self.match_host(host)) is not None:
                return ban
        return None

    def match(self, urls: Iterable[str], hosts: Iterable[str] = ()) -> Ban | None:
        """`find`, logging a match."""
        ban = self.find(urls, hosts)
        if ban is not None:
            log.info("banned link matched: %s (%s)", ban.label, ban.origin)
        return ban

    def find_in_text(self, text: str) -> Ban | None:
        """The first ban covering a link in `text`, clickable or not, or one
        nested in it (a redirect's destination, `with_nested_urls`), or a host
        it names bare (`mentioned_hosts`)."""
        urls = with_nested_urls(extract_urls(text))
        if (ban := self.find(urls)) is not None:
            return ban
        hosts = extract_hostnames(text)
        if not hosts or self.find((), hosts) is None:  # cheap: most messages stop here
            return None
        return self.find((), mentioned_hosts(text))

    def allowed_entry(self, url: str) -> Allow | None:
        """The allow entry covering `url`: its own, or its site's (a parent
        domain's too)."""
        if (allow := self._allows.get(url)) is not None:
            return allow
        host = host_of(url)
        if not host or not self._allows:
            return None
        host = ban_host(host)
        if self.is_shared(host):  # anyone publishes there: only its own entry
            return None
        for allow in self._allows.values():
            if allow.host_wide and _on_host(host, allow.host) and not self.is_shared(allow.host):
                return allow
        return None

    def allowed(self, url: str) -> bool:
        """Whether a moderator unbanned `url` (or its site): VirusTotal doesn't
        ban it again."""
        return self.allowed_entry(url) is not None

    def _host_wide(self, url: str, host: str, source: BanSource, host_wide: bool | None) -> bool:
        if self.is_shared(host):
            return False
        if host_wide is not None:
            return host_wide
        if source == "moderator":
            return True
        # VirusTotal: the site's root, unless a moderator allowed a link on the site
        return is_site_root(url) and not self._contradicted_allows(url, host, True)

    def _contradicted_allows(self, url: str, host: str, host_wide: bool) -> list[str]:
        """The allow entries a ban of `url` (on `host`) goes against."""
        return [
            allow.url
            for allow in self._allows.values()
            if allow.url == url
            or (allow.host_wide and _on_host(host, allow.host) and not self.is_shared(host))
            or (host_wide and _on_host(allow.host, host))
        ]

    async def add(
        self,
        db: Database,
        url: str,
        *,
        source: BanSource,
        score: str | None = None,
        by: int | None = None,
        host_wide: bool | None = None,
    ) -> Ban | None:
        """Ban `url` (as `extract_urls` writes it). `host_wide`: its whole site
        too; by default a moderator's ban is, VirusTotal's only for a site's
        root; never on shared hosting. A moderator's ban drops the allow
        entries it goes against. None when it was banned already (a link-only
        ban asked to cover its site is widened), has no host, or VirusTotal
        flagged a link a moderator allowed."""
        host = host_of(url)
        if not host:
            return None
        host = ban_host(host)
        wide = self._host_wide(url, host, source, host_wide)
        existing = self.find([url])
        if existing is not None and not (wide and not existing.host_wide):
            return None
        if source == "virustotal" and (allow := self.allowed_entry(url)) is not None:
            log.info(
                "not banning %s (%s): unbanned by a moderator (%s)",
                defang_url(url),
                score,
                defang_url(allow.target),
            )
            return None
        ban = Ban(url, host, source, score, by, utcnow(), wide)
        cleared = self._contradicted_allows(url, host, wide) if source == "moderator" else []
        async with db.transaction() as tx:
            await tx.execute(
                "INSERT OR REPLACE INTO link_bans "
                "(url, host, source, score, banned_by, banned_at, host_wide) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ban.url, ban.host, ban.source, ban.score, ban.banned_by, ban.banned_at, wide),
            )
            await tx.executemany("DELETE FROM link_allows WHERE url = ?", [(u,) for u in cleared])
        for allowed_url in cleared:
            del self._allows[allowed_url]
        self._index(ban)
        if existing is not None:
            self._reindex_hosts()
        log.info("banned link added: %s (%s)", ban.label, ban.origin)
        return ban

    async def remove(self, db: Database, url_or_host: str, *, by: int | None = None) -> int:
        """Unban a URL (exactly), or a host (every ban on it and its subdomains),
        forget their `link_scans` results and allow what was unbanned, so
        VirusTotal doesn't ban it again; returns how many bans went. Shared
        hosting is never allowed as a whole (as it is never banned as one):
        there only the unbanned URLs are."""
        url, host = normalise_target(url_or_host)
        if host is None:
            return 0
        now = utcnow()
        whole_site = url is None and not self.is_shared(host)
        if url is not None:
            gone = [url] if url in self._by_url else []
        else:
            gone = [u for u, ban in self._by_url.items() if _on_host(ban.host, host)]
        if not gone:
            allows = []
        elif whole_site:
            # the site's allow doesn't cover shared hosting under it
            # (storage.googleapis.com under googleapis.com): allow those URLs
            shared = [u for u in gone if self.is_shared(self._by_url[u].host)]
            allows = [
                Allow(site_url(host), host, True, by, now),
                *(Allow(u, self._by_url[u].host, False, by, now) for u in shared),
            ]
        else:
            allows = [Allow(u, self._by_url[u].host, False, by, now) for u in gone]
        async with db.transaction() as tx:
            await tx.executemany("DELETE FROM link_bans WHERE url = ?", [(u,) for u in gone])
            if whole_site:
                await _forget_scans_on_host(tx, host)
            else:
                forget = gone if url is None else [url]
                await tx.executemany("DELETE FROM link_scans WHERE url = ?", [(u,) for u in forget])
            await tx.executemany(
                "INSERT OR REPLACE INTO link_allows "
                "(url, host, host_wide, allowed_by, allowed_at) VALUES (?, ?, ?, ?, ?)",
                [(a.url, a.host, a.host_wide, a.allowed_by, a.allowed_at) for a in allows],
            )
        for u in gone:
            del self._by_url[u]
        for allow in allows:
            self._allows[allow.url] = allow
        self._reindex_hosts()
        log.info("banned link(s) removed: %d for %s", len(gone), url or host)
        return len(gone)

    def list(self) -> list[Ban]:
        """Every ban, newest first."""
        return sorted(self._by_url.values(), key=lambda b: b.banned_at, reverse=True)

    def list_allowed(self) -> list[Allow]:
        """Every allow entry, newest first."""
        return sorted(self._allows.values(), key=lambda a: a.allowed_at, reverse=True)


def _on_host(host: str, parent: str) -> bool:
    return host == parent or host.endswith("." + parent)


async def _forget_scans_on_host(db: Database, host: str) -> None:
    """Drop the `link_scans` rows of URLs on `host` or its subdomains ("www."
    included)."""
    rows = await db.fetchall("SELECT url FROM link_scans WHERE instr(url, ?) > 0", (host,))
    urls = [(r["url"],) for r in rows if (h := host_of(r["url"])) and _on_host(ban_host(h), host)]
    await db.executemany("DELETE FROM link_scans WHERE url = ?", urls)


URL_FORM_KV_KEY = "link_url_form"  # kv: the unmask.URL_FORM stored links are written in


async def renormalise_stored_urls(db: Database) -> int:
    """Rewrite the links stored in `link_bans`, `link_allows`, `link_scans` and
    the deferred checks (`link_checks_pending`, `link_check_posts`) as
    `extract_urls` writes them now (`unmask.renormalise_url`): once per
    `unmask.URL_FORM` (kv URL_FORM_KV_KEY), in one transaction. Rows that
    become one URL are merged: a ban keeps the whole-site one, else a
    moderator's, else the oldest; an allow the whole-site one, else the
    oldest; a VirusTotal result the most flagging one, else the newest; a
    deferred check the oldest one's row with the fewest attempts, the earliest
    retry and every post. Returns how many rows were rewritten. A form that
    lost something can't be undone (an older one wrote straße.de as strasse.de)."""
    if await db.kv_get(URL_FORM_KV_KEY) == str(URL_FORM):
        return 0
    async with db.transaction():
        rewritten = (
            await _renormalise_link_bans(db)
            + await _renormalise_link_allows(db)
            + await _renormalise_link_scans(db)
            + await _renormalise_deferred_checks(db)
        )
        await db.kv_set(URL_FORM_KV_KEY, str(URL_FORM))
    log.info("stored links in URL form %d: %d rewritten", URL_FORM, rewritten)
    return rewritten


def _renormalised_groups(rows: Iterable[Row], table: str) -> dict[str, list[Row]]:
    """`rows` by their URL as written now; only the URLs some row changes to
    (each change logged)."""
    groups: dict[str, list[Row]] = {}
    for row in rows:
        groups.setdefault(renormalise_url(row["url"]) or row["url"], []).append(row)
    changed = {url: g for url, g in groups.items() if any(r["url"] != url for r in g)}
    for url, group in changed.items():
        for row in group:
            if row["url"] != url:
                log.info("%s: %s -> %s", table, defang_url(row["url"]), defang_url(url))
    return changed


def _rewritten(url: str, group: list[Row]) -> int:
    return sum(row["url"] != url for row in group)


def _stored_host(url: str, old: str) -> str:
    host = host_of(url)
    return ban_host(host) if host else old


async def _renormalise_link_bans(db: Database) -> int:
    rows = await db.fetchall(
        "SELECT url, host, source, score, banned_by, banned_at, host_wide FROM link_bans"
    )
    rewritten = 0
    for url, group in _renormalised_groups(rows, "link_bans").items():
        keep = min(
            group,
            key=lambda r: (not r["host_wide"], r["source"] != "moderator", r["banned_at"]),
        )
        await db.executemany("DELETE FROM link_bans WHERE url = ?", [(r["url"],) for r in group])
        await db.execute(
            "INSERT INTO link_bans (url, host, source, score, banned_by, banned_at, host_wide) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                url,
                _stored_host(url, keep["host"]),
                keep["source"],
                keep["score"],
                keep["banned_by"],
                keep["banned_at"],
                keep["host_wide"],
            ),
        )
        rewritten += _rewritten(url, group)
    return rewritten


async def _renormalise_link_allows(db: Database) -> int:
    rows = await db.fetchall("SELECT url, host, host_wide, allowed_by, allowed_at FROM link_allows")
    rewritten = 0
    for url, group in _renormalised_groups(rows, "link_allows").items():
        keep = min(group, key=lambda r: (not r["host_wide"], r["allowed_at"]))
        await db.executemany("DELETE FROM link_allows WHERE url = ?", [(r["url"],) for r in group])
        await db.execute(
            "INSERT INTO link_allows (url, host, host_wide, allowed_by, allowed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                url,
                _stored_host(url, keep["host"]),
                keep["host_wide"],
                keep["allowed_by"],
                keep["allowed_at"],
            ),
        )
        rewritten += _rewritten(url, group)
    return rewritten


async def _renormalise_link_scans(db: Database) -> int:
    rows = await db.fetchall(
        "SELECT url, malicious, suspicious, harmless, undetected, checked_at FROM link_scans"
    )
    rewritten = 0
    for url, group in _renormalised_groups(rows, "link_scans").items():
        keep = max(
            group,
            key=lambda r: (r["malicious"] + r["suspicious"], r["malicious"], r["checked_at"]),
        )
        await db.executemany("DELETE FROM link_scans WHERE url = ?", [(r["url"],) for r in group])
        await db.execute(
            "INSERT INTO link_scans "
            "(url, malicious, suspicious, harmless, undetected, checked_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                url,
                keep["malicious"],
                keep["suspicious"],
                keep["harmless"],
                keep["undetected"],
                keep["checked_at"],
            ),
        )
        rewritten += _rewritten(url, group)
    return rewritten


async def _renormalise_deferred_checks(db: Database) -> int:
    rows = await db.fetchall(
        "SELECT url, created_at, attempts, next_try_at, charge_member, signed_url "
        "FROM link_checks_pending"
    )
    rewritten = 0
    for url, group in _renormalised_groups(rows, "link_checks_pending").items():
        keep = min(group, key=lambda r: r["created_at"])
        newest = max(group, key=lambda r: (r["signed_url"] is not None, r["created_at"]))
        posts: list[Row] = []
        for row in group:
            posts += await db.fetchall(
                "SELECT guild_id, channel_id, message_id, author_id, posted_at, staff "
                "FROM link_check_posts WHERE url = ?",
                (row["url"],),
            )
        await db.executemany(
            "DELETE FROM link_check_posts WHERE url = ?", [(r["url"],) for r in group]
        )
        await db.executemany(
            "DELETE FROM link_checks_pending WHERE url = ?", [(r["url"],) for r in group]
        )
        await db.execute(
            "INSERT INTO link_checks_pending "
            "(url, created_at, attempts, next_try_at, charge_member, signed_url) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                url,
                keep["created_at"],
                min(r["attempts"] for r in group),
                min(r["next_try_at"] for r in group),
                keep["charge_member"],
                newest["signed_url"],
            ),
        )
        await db.executemany(
            "INSERT OR IGNORE INTO link_check_posts (url, guild_id, channel_id, message_id, "
            "author_id, posted_at, staff) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(url, *tuple(p)) for p in posts],
        )
        rewritten += _rewritten(url, group)
    return rewritten


async def ban_flagged_scans(
    db: Database, bans: LinkBans, *, threshold: int, min_malicious: int = 0
) -> int:
    """Ban each link `link_scans` holds as malicious (`Score.is_malicious`)
    that no ban covers yet, oldest result first; returns how many were banned."""
    rows = await db.fetchall(
        "SELECT url, malicious, suspicious, harmless, undetected FROM link_scans "
        "ORDER BY checked_at"
    )
    added = 0
    for row in rows:
        score = Score(row["malicious"], row["suspicious"], row["harmless"], row["undetected"])
        if not score.is_malicious(threshold, min_malicious):
            continue
        if await bans.add(db, row["url"], source="virustotal", score=str(score)) is not None:
            added += 1
    log.info("banned %d link(s) VirusTotal flagged before (link_scans)", added)
    return added


class BannedLinkDetector:
    """A banned link: SECURITY (quarantined until a moderator acts) where it
    can be clicked; quoted (in code or defanged: a member warning others) or
    only named without its scheme ("evil.com is down"), HIGH: never a
    quarantine."""

    name = "banned_link"
    severity = Severity.SECURITY

    def __init__(self, bans: LinkBans) -> None:
        self.bans = bans

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        ban = self.bans.find_in_text(msg.content)
        # a clickable link may open a host only another reading of the text
        # names ("https://nhl.com\@evil.com": its escape read); every link has a "/"
        links = clickable_urls(msg.content) if ban is not None or "/" in msg.content else []
        clickable = self.bans.find(links)
        found = clickable or ban
        if found is None:
            return None
        log.info("banned link posted by %s: %s (%s)", msg.author_id, found.label, found.origin)
        if clickable is not None:
            reason = f"banned link: {clickable.label} ({clickable.origin})"
            return Verdict(Severity.SECURITY, reason, self.name, (msg.message_id,))
        if self.bans.find(with_nested_urls(links)) is not None:
            how = "inside another link"
        elif self.bans.find_in_text(clickable_text(msg.content)) is not None:
            how = "named, not a clickable link"
        else:
            how = "quoted: in code or defanged"
        reason = f"banned link ({how}): {found.label} ({found.origin})"
        return Verdict(Severity.HIGH, reason, self.name, (msg.message_id,))
