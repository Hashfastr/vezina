"""Links that pretend to be Discord's own (`discord_lookalike`). Pure.

Rule-based, so a new fake is caught without a list entry. Each host a message
names (as `unmask.extract_hostnames` reads it: percent-encoding, fullwidth
dots, punycode and lookalike letters undone) is judged by `judge_host`:

1. Discord's own domains (OFFICIAL_DOMAINS) and their subdomains are fine.
2. A host with one of them inside, followed by more (discord.gg.xyz.cc,
   discordapp.com-gift.ru, discord.gift-nitro.ru): "embedded official domain".
   It must start a label (or follow a "-"), so paradis.gdansk.pl isn't dis.gd.
3. The registrable name (the label before the public suffix: co.uk and the
   like, and shared hosting such as pages.dev where anyone gets a subdomain)
   is "discord" or "discordapp" misspelt, after reading leetspeak and
   lookalike letter pairs (dlscord, disc0rd, discorcl, discrod, discord-app,
   discord.ru): "lookalike of discord". Damerau-Levenshtein distance at most
   2, on the whole name or one of its hyphen-separated parts, with limits:
   - at least 6 characters (disco, scord), and not a real word or name that
     happens to be close, as written (discard, discos, discogs, discours,
     discorso: REAL_NEAR_MISSES; disc0gs still counts);
   - 2 edits only for a name with a "d" first or second, as fakes keep it
     (dicsords, discolb, xdicsord); others need 1 (aiscore, iscorp, fixcord
     are other names, fiscord is still a fake). See MAX_DISTANCE;
   - a name holding "discord" exactly plus 2 or more letters is a compound
     ("discordia", "mydiscord"), not a misspelling: only a near "discordapp"
     (discordap, discordapps) counts. Compounds are rule 4's job.
   A non-ASCII host whose lookalike letters fold to an official domain
   (discord.com spelt with a Cyrillic o) is a lookalike too. Written without
   a scheme, a name that is exactly "discord" or "discordapp" is no
   lookalike: "see you in the discord.Anyway" and "Discord.js" only miss a
   space (one spelt in lookalike letters still is).
4. The registrable name has "discord" (or a rule-3 lookalike) and a bait word
   (BAIT_WORDS: nitro, gift, free, ...): "discord + 'nitro'".
5. Known third-party Discord sites (ALLOWED_THIRD_PARTY, plus `[moderation]
   discord_lookalike_allow`) and their subdomains are never flagged.

`DiscordLookalikeDetector` acts like the banned-link detector: SECURITY
(quarantine) for a clickable link (with its scheme, outside code, not
defanged); HIGH when it is only quoted (in code or defanged) or named without
a scheme. Hosts only inside another URL's path or query don't count.

Cheap per message: hosts are judged once each (cached), most are rejected by
a few set lookups, and the edit distance only runs on names of 6 to 12
characters.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from vezina.moderation.clickable import clickable_text, clickable_urls
from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    domain_matches,
)
from vezina.moderation.linkbans import SHARED_HOSTS, mentioned_hosts
from vezina.moderation.unmask import extract_hostnames, extract_urls, fold_confusables
from vezina.moderation.virustotal import host_of
from vezina.services.defang import defang_url

OFFICIAL_DOMAINS = frozenset(
    {
        "discord.com",
        "discord.gg",
        "discord.gift",
        "discord.new",
        "discord.media",
        "discord.co",
        "discord.dev",
        "discord.design",
        "discord.store",
        "discord.tools",
        "discordapp.com",
        "discordapp.net",
        "discordcdn.com",
        "discordstatus.com",
        "discordmerch.com",
        "discordpartygames.com",
        "dis.gd",
    }
)

# Legitimate sites about Discord whose names look like it (subdomains included).
ALLOWED_THIRD_PARTY = frozenset(
    {
        "discord.me",
        "discords.com",
        "discordbotlist.com",
        "discordservers.com",
        "discordlist.gg",
        "discordhome.com",
        "discord.bots.gg",
        "disboard.org",
        "top.gg",
        "discordbots.org",  # top.gg's old name
        "discordjs.guide",
        "discord.js.org",
        "discordpy.readthedocs.io",
        # Discloud, a Discord bot host. Its own site only: discloud.app hosts
        # users' sites (<id>.discloud.app), so it is a shared host (linkbans
        # SHARED_HOSTS), judged by the label before it.
        "discloud.com",
    }
)

BRANDS = ("discord", "discordapp")
BAIT_WORDS = (
    "nitro",
    "gift",
    "gifts",
    "free",
    "promo",
    "airdrop",
    "steam",
    "claim",
    "verify",
    "verification",
    "login",
    "auth",
    "giveaway",
    "drop",
    "boost",
    "hypesquad",
    "support",
    "security",
    "appeal",
)
# Real words and names within rule 3's distance of "discord", matched as
# written (not as read: dlscard is a fake): not lookalikes.
REAL_NEAR_MISSES = frozenset(
    {
        # English
        "discard",
        "discards",
        "discern",
        "discoid",
        "discoids",
        "discoed",
        "discos",
        "disport",
        "discworld",
        "clifford",
        # French and Italian for "speech"
        "discours",
        "discorso",
        # names: Discogs, India's power distribution companies, DisCon
        "discogs",
        "discom",
        "discoms",
        "discon",
    }
)
# Public suffixes of two labels (a cheap stand-in for the Public Suffix List).
TWO_LEVEL_SUFFIXES = frozenset(
    f"{second}.{tld}"
    for tld, seconds in {
        "uk": ("co", "org", "me", "ltd", "plc", "net", "ac", "gov"),
        "br": ("com", "net", "org"),
        "ru": ("com", "net", "org", "pp"),
        "ua": ("com", "net", "org", "co", "pp"),
        "au": ("com", "net", "org"),
        "nz": ("co", "net", "org"),
        "jp": ("co", "ne", "or"),
        "kr": ("co", "or"),
        "in": ("co", "net", "org"),
        "za": ("co", "org"),
        "cn": ("com", "net", "org"),
        "tw": ("com", "net", "org"),
        "hk": ("com", "net", "org"),
        "sg": ("com", "net", "org"),
        "my": ("com", "net", "org"),
        "id": ("co", "or", "web"),
        "ph": ("com", "net", "org"),
        "vn": ("com", "net"),
        "th": ("co", "in"),
        "il": ("co", "org"),
        "tr": ("com", "net", "org"),
        "mx": ("com", "org"),
        "ar": ("com", "org"),
        "co": ("com", "net"),
        "pe": ("com",),
        "ve": ("com",),
        "pl": ("com", "net", "org"),
        "ng": ("com",),
        "pk": ("com",),
        "sa": ("com",),
        "eg": ("com",),
    }.items()
    for second in seconds
)
# Shared hosting: the label before it is someone's own site name.
_PRIVATE_SUFFIXES = SHARED_HOSTS - OFFICIAL_DOMAINS

MIN_LOOKALIKE = 6  # characters: "disco" and "scord" are words, not fakes
MAX_LOOKALIKE = 30  # the edit distance only runs on short names
# Rule 3's edits; this many only for a name with a "d" first or second, else 1,
# as fakes keep the "d". Measured in Dec 2026: of the 4461 hosts flagged in
# public Discord scam-domain lists (nikolaischunk/discord-phishing-links,
# Discord-AntiScam/scam-links), it clears 3 (rscord.xyz, liscordl.*); in the
# Tranco top million, 12 real sites (aiscore.com, iscorp.com, fixcord.gg, ...).
MAX_DISTANCE = 2

# Leetspeak and lookalike letters, read as the letter they imitate ("l" and
# "1" as "i": "discord" has an i, no l). One character each: positions stay.
_LEET = str.maketrans("01l|3457", "oiiieast")
_LETTER_PAIRS = (("cl", "d"), ("rn", "m"), ("vv", "w"))
_REPEATED_I = re.compile(r"i{2,}")
_BAIT = re.compile(
    "|".join(re.escape(w.translate(_LEET)) for w in sorted(BAIT_WORDS, key=len, reverse=True))
)
# what may follow an embedded official domain: anything after a "discord..."
# one (discord.giftnitro.ru), a new label or "-" after a short one (dis.gd)
_EMBEDDED_CONTINUES = {
    domain: re.compile(r"[\w.-]" if domain.startswith("discord") else r"[.-]")
    for domain in OFFICIAL_DOMAINS
}


def _skeleton(name: str) -> str:
    """`name` as the letters it imitates: lookalike pairs ("cl" for "d") and
    leetspeak read, repeated i's collapsed, hyphens and dots dropped."""
    for pair, letter in _LETTER_PAIRS:
        name = name.replace(pair, letter)
    name = name.translate(_LEET).replace("-", "").replace(".", "")
    return _REPEATED_I.sub("i", name)


def damerau_levenshtein(a: str, b: str) -> int:
    """Edits (insert, delete, substitute, swap two neighbours) from `a` to `b`
    (optimal string alignment)."""
    previous2: list[int] = []
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i] + [0] * len(b)
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                current[j] = min(current[j], previous2[j - 2] + 1)
        previous2, previous = previous, current
    return previous[-1]


def _near(skeleton: str, brand: str, limit: int) -> bool:
    return abs(len(skeleton) - len(brand)) <= limit and (
        damerau_levenshtein(skeleton, brand) <= limit
    )


def is_lookalike(name: str, *, real_words: bool = True) -> bool:
    """Whether `name` (a registrable name or part of one, as written)
    misspells "discord" or "discordapp" (rule 3; see the module docstring).
    `real_words`: a real word or brand near "discord" (REAL_NEAR_MISSES) isn't
    one; False beside a bait word (rule 4): "discogs-nitro" is still bait."""
    if real_words and name.replace("-", "") in REAL_NEAR_MISSES:
        return False
    skeleton = _skeleton(name)
    if not MIN_LOOKALIKE <= len(skeleton) <= MAX_LOOKALIKE:
        return False
    if "discord" in skeleton and len(skeleton) - len("discord") >= MAX_DISTANCE:
        return _near(skeleton, "discordapp", 1)  # a compound, unless near "discordapp"
    limit = MAX_DISTANCE if "d" in skeleton[:2] else 1
    return any(_near(skeleton, brand, limit) for brand in BRANDS)


def registrable_name(host: str) -> str | None:
    """The label before `host`'s public suffix (its TLD, a TWO_LEVEL_SUFFIXES
    one, or shared hosting); None for a bare suffix or an IP address."""
    labels = host.split(".")
    if len(labels) < 2 or labels[-1].isdigit():
        return None
    suffix = domain_matches(host, _PRIVATE_SUFFIXES)
    if suffix is None and ".".join(labels[-2:]) in TWO_LEVEL_SUFFIXES:
        suffix = ".".join(labels[-2:])
    size = suffix.count(".") + 1 if suffix else 1
    return labels[-size - 1] if len(labels) > size else None


def _embeds_official(host: str) -> bool:
    """Rule 2: an official domain starts a label (or follows "-") in `host`
    and more follows it (a longer official domain ending the host doesn't:
    x-discord.com isn't discord.co plus "m")."""
    for domain in OFFICIAL_DOMAINS:
        start = host.find(domain)
        while start != -1:
            end = start + len(domain)
            if (
                (start == 0 or host[start - 1] in ".-")
                and end < len(host)
                and _EMBEDDED_CONTINUES[domain].match(host, end)
                and not any(
                    host.startswith(longer, start) and start + len(longer) == len(host)
                    for longer in OFFICIAL_DOMAINS
                )
            ):
                return True
            start = host.find(domain, start + 1)
    return False


def _bait(name: str) -> str | None:
    """Rule 4: the bait word in `name` (a registrable label) when it also has
    "discord" or a lookalike of it."""
    words = list(_BAIT.finditer(name.translate(_LEET)))
    if not words:
        return None
    rest = name
    for m in words:
        rest = rest[: m.start()] + "-" * (m.end() - m.start()) + rest[m.end() :]
    parts = [p for p in rest.split("-") if p]
    if not (
        "discord" in _skeleton(name)
        or is_lookalike(rest, real_words=False)
        or any(is_lookalike(p, real_words=False) for p in parts)
    ):
        return None
    found = {m.group() for m in words}
    return next(w for w in BAIT_WORDS if w.translate(_LEET) in found)


@lru_cache(maxsize=4096)
def judge_host(
    host: str, allowed: frozenset[str] = ALLOWED_THIRD_PARTY, *, bare: bool = False
) -> str | None:
    """Why `host` (lowercased, as `extract_hostnames` gives it) pretends to be
    Discord, or None: "embedded official domain", "lookalike of discord" or
    "discord + 'nitro'". `bare`: written without a scheme, where a name that
    is exactly "discord" or "discordapp" ("discord.Anyway", "Discord.js": a
    missing space) is no lookalike."""
    if any(label.startswith("xn--") for label in host.split(".")):
        return None  # its Unicode form is judged
    if not host.isascii():
        # discord.com with a Cyrillic o; extract_hostnames gives the folded
        # form too, judged as itself
        folded = fold_confusables(host)
        if domain_matches(folded, OFFICIAL_DOMAINS):
            return "lookalike of discord"
        name = registrable_name(host)
        if bare and name and not name.isascii() and registrable_name(folded) in BRANDS:
            return "lookalike of discord"  # the name itself spelt in lookalike letters
        return None
    if domain_matches(host, OFFICIAL_DOMAINS) or domain_matches(host, allowed):
        return None
    if ("discord" in host or "dis.gd" in host) and _embeds_official(host):
        return "embedded official domain"
    name = registrable_name(host)
    if name is None:
        return None
    parts = name.split("-")
    candidates = [name, *parts] if len(parts) > 1 else [name]
    lookalikes = [n for n in candidates if is_lookalike(n)]
    # a misspelt brand names itself first (d1scord-nitro); "discord" spelt
    # right beside a bait word is the bait's (discord-nitro)
    if any(n not in BRANDS for n in lookalikes):
        return "lookalike of discord"
    if (bait := _bait(name)) is not None:
        return f"discord + '{bait}'"
    return "lookalike of discord" if lookalikes and not bare else None


def _url_hosts(urls: Iterable[str]) -> set[str]:
    """Each URL's host in every form `extract_hostnames` gives it."""
    hosts: set[str] = set()
    for url in urls:
        if host := host_of(url):
            hosts |= extract_hostnames(host)
    return hosts


class DiscordLookalikeDetector:
    """A link pretending to be Discord's (see the module docstring): SECURITY
    clickable, HIGH quoted or named."""

    name = "discord_lookalike"

    def __init__(self, allow: Iterable[str] = ()) -> None:
        self.allowed = ALLOWED_THIRD_PARTY | frozenset(allow)

    def _first(self, hosts: Iterable[str], *, bare: bool = False) -> tuple[str, str] | None:
        """(host, why) for the first host that pretends to be Discord, in a
        stable order (ASCII forms first)."""
        for host in sorted(hosts, key=lambda h: (not h.isascii(), h)):
            if (why := judge_host(host, self.allowed, bare=bare)) is not None:
                return host, why
        return None

    def _named(self, text: str) -> tuple[str, str] | None:
        """A host pretending to be Discord in a URL of `text` or written bare,
        not one only inside another URL's path or query; one written without a
        scheme is judged `bare`."""
        if self._first(extract_hostnames(text)) is None:  # cheap: most messages stop here
            return None
        schemed = _url_hosts(extract_urls(text, schemed_only=True))
        if (found := self._first(schemed)) is not None:
            return found
        bare = _url_hosts(extract_urls(text)) | mentioned_hosts(text)
        return self._first(bare - schemed, bare=True)

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        named = self._named(msg.content)
        if named is None:
            return None
        if (clickable := self._first(_url_hosts(clickable_urls(msg.content)))) is not None:
            return Verdict(Severity.SECURITY, _reason(*clickable), self.name, (msg.message_id,))
        if self._named(clickable_text(msg.content)) is not None:
            how = "named, not a clickable link"
        else:
            how = "quoted: in code or defanged"
        return Verdict(Severity.HIGH, _reason(*named, how=how), self.name, (msg.message_id,))


def _reason(host: str, why: str, *, how: str = "") -> str:
    shown = defang_url(host).replace("`", "")
    qualifier = f" ({how})" if how else ""
    return f"pretends to be Discord{qualifier}: `{shown}` ({why})"
