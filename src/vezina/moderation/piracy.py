"""Piracy links (WARN): links to unofficial streaming / replay sites. Pure.

The list is datasets/piracy_domains.txt (`Wordlists.piracy_domains`). A line is
either
  - a domain: that host and every subdomain of it (`streameast.ga` also covers
    `v2.streameast.ga`), found in URLs, markdown links and bare text; or
  - a host with a path (`reddit.com/r/piracy`): links to that host or its
    subdomains (`old.reddit.com`, `www.reddit.com`) whose path is that path or
    below it (`/r/piracy/comments/...`), case-insensitive. `/r/piracymemes`
    is a different path and doesn't match. Plain text such as "r/piracy" with
    no host isn't a link and is left alone; or
  - `name:` and a site name (`name:streameast`): any host with a label that
    contains it (`streameast.app`, `thestreameast.to`, `v5.gostreameast.link`),
    for site families that keep moving to new domains. Only for names no
    ordinary site uses.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    domain_matches,
    extract_hostnames,
)

# Pieces of text that can hold one link: markdown and <...> wrappers cut it.
_CHUNK = re.compile(r"[^\s<>()\[\]\"'`|*]+")
_SCHEME = re.compile(r"^(?:[a-z][a-z0-9+.-]*:)?//")
_HOST = re.compile(r"[a-z0-9.-]+")
_PORT = re.compile(r":\d*")
_TRAILING = ".,!?;:_~"


NAME_PREFIX = "name:"


def split_names(entries: Iterable[str]) -> tuple[list[str], frozenset[str]]:
    """(other lines, `name:` site names)."""
    rest, names = [], set()
    for entry in entries:
        entry = entry.strip().casefold()
        if entry.startswith(NAME_PREFIX):
            if name := entry[len(NAME_PREFIX) :].strip().strip("."):
                names.add(name)
        else:
            rest.append(entry)
    return rest, frozenset(names)


def split_rules(entries: Iterable[str]) -> tuple[frozenset[str], dict[str, tuple[str, ...]]]:
    """(domains, {host: path prefixes}) from list lines; casefolded, `www.` dropped."""
    domains: set[str] = set()
    paths: dict[str, set[str]] = {}
    for entry in entries:
        entry = _SCHEME.sub("", entry.strip().casefold())
        host, slash, path = entry.partition("/")
        host = host.strip(".").removeprefix("www.")
        path = "/" + path.strip("/")
        if not host:
            continue
        if slash and path != "/":
            paths.setdefault(host, set()).add(path)
        else:
            domains.add(host)
    return frozenset(domains), {h: tuple(sorted(p)) for h, p in paths.items()}


def links_with_paths(text: str) -> list[tuple[str, str]]:
    """(host, path) for every host-then-"/" link in `text`, casefolded; the path
    has no query/fragment and no trailing slash or punctuation."""
    found = []
    for chunk in _CHUNK.findall(text.casefold()):
        chunk = _SCHEME.sub("", chunk.lstrip(_TRAILING))
        head, at, tail = chunk.partition("@")
        if at and "/" not in head:  # user:pass@host/...
            chunk = tail
        host_match = _HOST.match(chunk)
        if not host_match:
            continue
        rest = chunk[host_match.end() :]
        if port := _PORT.match(rest):
            rest = rest[port.end() :]
        if not rest.startswith("/"):
            continue
        path = re.split(r"[?#]", rest, maxsplit=1)[0].rstrip(_TRAILING).rstrip("/")
        host = host_match.group().strip(".")
        if "." in host:
            found.append((host, path or "/"))
    return found


def _path_under(path: str, prefix: str) -> bool:
    path = re.sub(r"/{2,}", "/", path)
    return path == prefix or path.startswith(prefix + "/")


class PiracyLinkDetector:
    name = "piracy_link"

    def __init__(self, entries: Iterable[str]):
        rest, self.names = split_names(entries)
        self.domains, self.paths = split_rules(rest)
        self._path_hosts = frozenset(self.paths)

    def find(self, text: str) -> str | None:
        """The list entry a link in `text` matches, or None."""
        for host in sorted(extract_hostnames(text)):
            if domain := domain_matches(host, self.domains):
                return domain
            labels = host.split(".")[:-1]  # the TLD is no site name
            for name in sorted(self.names):
                if any(name in label for label in labels):
                    return NAME_PREFIX + name
        if not self.paths:
            return None
        for host, path in links_with_paths(text):
            if rule_host := domain_matches(host, self._path_hosts):
                for prefix in self.paths[rule_host]:
                    if _path_under(path, prefix):
                        return rule_host + prefix
        return None

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        entry = self.find(msg.content)
        if entry is None:
            return None
        return Verdict(Severity.WARN, f"piracy link: {entry}", self.name, (msg.message_id,))
