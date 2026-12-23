"""Banned links: links known to be malicious, so they are acted on at once
and never looked up on VirusTotal again.

A ban comes from VirusTotal (a link it flagged) or from a moderator
(`/linkban add`). Each is stored in `link_bans` under the URL as
`vezina.moderation.unmask.extract_urls` writes it. A ban also covers the
URL's whole host and its subdomains (`host_wide`), unless the host is shared
hosting (SHARED_HOSTS, VirusTotal's SKIP_DOMAINS, `[virustotal]
skip_domains`, and their subdomains), where one bad page says nothing about
the rest: there only the exact URL is banned. A leading "www." is dropped
from the host, so a ban on www.evil.com covers evil.com too.

`LinkBans` keeps every ban in memory (loaded once, `load`), so `match` is a
dict lookup per URL plus a set lookup per host label: cheap enough for
on_message. `remove` also drops the `link_scans` rows of what it unbans, so
VirusTotal checks the link afresh instead of re-banning it from its cache.
`ban_flagged_scans` turns the malicious results `link_scans` already holds
into bans (at startup: results from before bans existed).

`BannedLinkDetector` is the moderation detector: a banned link posted where
it can be clicked is SECURITY; quoted (in code or defanged), HIGH, as
`PhishingDomainDetector` does.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from vezina.db import Database, utcnow
from vezina.moderation.clickable import clickable_text
from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    domain_matches,
)
from vezina.moderation.unmask import extract_hostnames, extract_urls
from vezina.moderation.virustotal import SKIP_DOMAINS, Score, host_of
from vezina.services.defang import defang_url

log = logging.getLogger(__name__)

type BanSource = Literal["virustotal", "moderator"]

# Hosting where anyone can publish under the host (pages, files, short links,
# Discord's CDN): a ban there covers the exact URL only. Subdomains included.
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
        "linktr.ee",
        "bit.ly",
        "t.co",
        "tinyurl.com",
        "is.gd",
        "cutt.ly",
        "rebrand.ly",
        "discord.com",
        "discord.gg",
        "cdn.discordapp.com",
        "media.discordapp.net",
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


def ban_host(host: str) -> str:
    """The host a ban is stored under: lowercased, no trailing dot or "www."."""
    host = host.casefold().rstrip(".")
    return host.removeprefix("www.") if host.count(".") > 1 else host


_DEFANGED = re.compile(r"\[\.\]|\(\.\)|\{\.\}|[\[({]dot[\])}]|\[(:|://)\]", re.IGNORECASE)


def _refang(match: re.Match[str]) -> str:
    return match.group(1) or "."


def normalise_target(target: str) -> tuple[str | None, str | None]:
    """(url, host) for what a moderator typed, defanged or not (as /linkban
    list shows it): url is None for a bare host or a site's root ("evil.com",
    "https://evil.com/"); host is None when nothing link-like was typed."""
    target = _DEFANGED.sub(_refang, target.strip().strip("`"))
    urls = extract_urls(target) or extract_urls("https://" + target)
    if not urls:
        return None, None
    url = urls[0]
    host = host_of(url)
    if not host or "." not in host:
        return None, None
    parts = urlsplit(url)
    if parts.path in ("", "/") and not parts.query:
        return None, ban_host(host)
    return url, ban_host(host)


class LinkBans:
    """Every banned link, in memory; the database is written first."""

    def __init__(self, *, skip_domains: Iterable[str] = ()) -> None:
        self._shared = SHARED_HOSTS | SKIP_DOMAINS | frozenset(skip_domains)
        self._by_url: dict[str, Ban] = {}
        self._hosts: dict[str, Ban] = {}  # host-wide bans by host (the first one)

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
        rows = await db.fetchall(
            "SELECT url, host, source, score, banned_by, banned_at, host_wide FROM link_bans "
            "ORDER BY banned_at"
        )
        self._by_url, self._hosts = {}, {}
        for row in rows:
            self._index(
                Ban(
                    row["url"],
                    row["host"],
                    row["source"],
                    row["score"],
                    row["banned_by"],
                    row["banned_at"],
                    bool(row["host_wide"]),
                )
            )
        log.info("loaded %d banned link(s), %d host-wide", len(self._by_url), len(self._hosts))

    def match_host(self, host: str) -> Ban | None:
        """The host-wide ban covering `host` (or a parent domain of it)."""
        if not self._hosts:
            return None
        labels = ban_host(host).split(".")
        for i in range(len(labels) - 1):
            if (ban := self._hosts.get(".".join(labels[i:]))) is not None:
                return ban
        return None

    def find(self, urls: Iterable[str], hosts: Iterable[str] = ()) -> Ban | None:
        """The first ban covering one of `urls` (as `extract_urls` writes them)
        or `hosts` (bare hosts, as `extract_hostnames` gives them)."""
        for url in urls:
            if (ban := self._by_url.get(url)) is not None:
                return ban
            if (host := host_of(url)) and (ban := self.match_host(host)) is not None:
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

    async def add(
        self,
        db: Database,
        url: str,
        *,
        source: BanSource,
        score: str | None = None,
        by: int | None = None,
    ) -> Ban | None:
        """Ban `url` (as `extract_urls` writes it), host-wide unless the host is
        shared; None when it was banned already (or has no host)."""
        host = host_of(url)
        if not host or self.find([url]) is not None:
            return None
        host = ban_host(host)
        ban = Ban(url, host, source, score, by, utcnow(), not self.is_shared(host))
        await db.execute(
            "INSERT OR IGNORE INTO link_bans "
            "(url, host, source, score, banned_by, banned_at, host_wide) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ban.url, ban.host, ban.source, ban.score, ban.banned_by, ban.banned_at, ban.host_wide),
        )
        self._index(ban)
        log.info("banned link added: %s (%s)", ban.label, ban.origin)
        return ban

    async def remove(self, db: Database, url_or_host: str) -> int:
        """Unban a URL (exactly), or a host (every ban on it and its subdomains),
        and forget their `link_scans` results; returns how many bans went."""
        url, host = normalise_target(url_or_host)
        if host is None:
            return 0
        if url is not None:
            gone = [url] if url in self._by_url else []
        else:
            gone = [u for u, ban in self._by_url.items() if _on_host(ban.host, host)]
        async with db.transaction() as tx:
            await tx.executemany("DELETE FROM link_bans WHERE url = ?", [(u,) for u in gone])
            if url is not None:
                await tx.execute("DELETE FROM link_scans WHERE url = ?", (url,))
            else:
                await _forget_scans_on_host(tx, host)
        for u in gone:
            del self._by_url[u]
        self._reindex_hosts()
        log.info("banned link(s) removed: %d for %s", len(gone), url or host)
        return len(gone)

    def list(self) -> list[Ban]:
        """Every ban, newest first."""
        return sorted(self._by_url.values(), key=lambda b: b.banned_at, reverse=True)


def _on_host(host: str, parent: str) -> bool:
    return host == parent or host.endswith("." + parent)


async def _forget_scans_on_host(db: Database, host: str) -> None:
    """Drop the `link_scans` rows of URLs on `host` or its subdomains ("www."
    included)."""
    rows = await db.fetchall("SELECT url FROM link_scans WHERE instr(url, ?) > 0", (host,))
    urls = [(r["url"],) for r in rows if (h := host_of(r["url"])) and _on_host(ban_host(h), host)]
    await db.executemany("DELETE FROM link_scans WHERE url = ?", urls)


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
    can be clicked; only quoted (in code or defanged: a member warning
    others), HIGH."""

    name = "banned_link"
    severity = Severity.SECURITY

    def __init__(self, bans: LinkBans) -> None:
        self.bans = bans

    def _find(self, text: str) -> Ban | None:
        return self.bans.find(extract_urls(text), extract_hostnames(text))

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        ban = self._find(msg.content)
        if ban is None:
            return None
        clickable = self._find(clickable_text(msg.content))
        found = clickable or ban
        log.info("banned link posted by %s: %s (%s)", msg.author_id, found.label, found.origin)
        if clickable is not None:
            reason = f"banned link: {clickable.label} ({clickable.origin})"
            return Verdict(Severity.SECURITY, reason, self.name, (msg.message_id,))
        reason = f"banned link (quoted: in code or defanged): {ban.label} ({ban.origin})"
        return Verdict(Severity.HIGH, reason, self.name, (msg.message_id,))
