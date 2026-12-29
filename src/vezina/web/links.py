"""Bet links (vezina-ojs.2): a member's private link to the bet page, one per
/bet panel, stored in bet_links (migration 064).

A link is `public_url/<token>`, the token a bearer secret of TOKEN_BYTES
random bytes (secrets.token_urlsafe). Only its SHA-256 (`token_hash`) is
stored: a database copy opens no link. The token is never logged (log lines
name a link by `short`, its hash's first HASH_SHOWN characters) and only ever
sent ephemerally or in a DM.

Lifetime: a link to a slip not yet placed (a draft) works for [web]
link_hours from its creation (`expires_at`); once a bet is placed from it
(`attach`) the same link shows that bet while it is open and until
PLACED_DAYS after it settles (`expiry`). A revoked link is dead at once:
a member has one live draft link, their newest (`revoke_drafts` as /bet
makes one), and a link posted in the guild is revoked (`posted_tokens`,
`revoke_posted`: cogs.web removes the message); what shows or logs a
message hides its tokens (`mask_tokens`; the web server's logs:
`mask_path_tokens`). With [web] off every link is revoked at startup
(`revoke_all`).
`delete_dead` removes the dead rows (cogs.web runs it hourly); a wiped or
purged member's links go with them (privacy PERSONAL_ROWS), and a deleted
bet's with it (ON DELETE CASCADE).

The draft (vezina.parlays.draft Draft, JSON in bet_links.slip; None: an
empty slip) is the one slip a /bet panel and its page both edit (vezina-ojs.8):
offer keys (vezina.parlays.offers offer_key), the stake and who sees the
bet. Each side reads it (`lookup`: the draft and its `version`) and writes it
with the version it read (`save_draft`): every change to the link adds one
to the version (migration 065), so a save made on a stale version is
refused (`Conflict`, with the link as it is now) instead of overwriting the
other side's change. Placing attaches the bet in the same transaction as
it is stored, and only to the version placed (`claim`: placing.Betting.place),
so the panel and the page can't both place one draft.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from vezina.db import Database, Row
from vezina.parlays.draft import Draft

log = logging.getLogger(__name__)

TOKEN_BYTES = 16  # 128 random bits
TOKEN_LENGTH = 22  # token_urlsafe's length for TOKEN_BYTES: base64url, no padding
TOKEN_SHAPE = re.compile(rf"[A-Za-z0-9_-]{{{TOKEN_LENGTH}}}")
HASH_SHOWN = 8  # a link's name in the logs: its hash's first characters
PLACED_DAYS = 30  # a placed bet's link works this long after the bet settles
NEW_VERSION = 0  # a new link's draft version (bet_links.version's default)
TOKEN_MASK = "hidden-bet-link"  # a bet link's token where a message is shown or logged


@dataclass(frozen=True)
class BetLink:
    """A live link's row (`lookup`)."""

    token_hash: str
    user_id: int
    draft: Draft | None
    parlay_id: int | None  # the bet placed from it, if any
    expires_at: datetime | None  # a draft's end; None once a bet is placed
    version: int  # one more with each change: a draft saved, the bet attached


@dataclass(frozen=True)
class Conflict:
    """A draft `save_draft` refused: the link changed since the version the
    save was made on. `link` is the link as it is now (its draft and version,
    or the bet placed from it); None: it is no live link any more."""

    link: BetLink | None


def new_token() -> str:
    """A fresh link token: TOKEN_BYTES random bytes, base64url (TOKEN_SHAPE)."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_hash(token: str) -> str:
    """What bet_links stores for `token`: its SHA-256, hex."""
    return hashlib.sha256(token.encode()).hexdigest()


def short(hashed: str) -> str:
    """A link's name in the logs: never the token, only its hash's start."""
    return hashed[:HASH_SHOWN]


def url(public_url: str, token: str) -> str:
    """The link members open: [web] public_url (no trailing slash) and the token."""
    return f"{public_url}/{token}"


def page_hosts(public_url: str) -> tuple[str, ...]:
    """The bet page's host (lower case), if [web] public_url names one: a
    link to it carries a member's token, so VirusTotal never gets it."""
    host = urlsplit(public_url).hostname
    return (host.rstrip("."),) if host else ()


def expiry(expires_at: datetime | None, settled_at: datetime | None) -> datetime | None:
    """When a link stops working: a draft's `expires_at`; a placed bet's link
    PLACED_DAYS after the bet settled (`settled_at`), never while it is open
    (None)."""
    if expires_at is not None:
        return expires_at
    return settled_at + timedelta(days=PLACED_DAYS) if settled_at is not None else None


def is_live(
    revoked: bool, expires_at: datetime | None, settled_at: datetime | None, now: datetime
) -> bool:
    """Whether a link still opens at `now`: not revoked, before its `expiry`."""
    end = expiry(expires_at, settled_at)
    return not revoked and (end is None or now < end)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _slip(draft: Draft | None) -> str | None:
    return draft.to_json() if draft is not None else None


async def create(db: Database, user_id: int, now: datetime, hours: int) -> str:
    """A new draft link of `user_id`'s (an empty slip), working `hours` ([web]
    link_hours) from `now`; returns its token (stored only hashed)."""
    token = new_token()
    hashed = token_hash(token)
    expires = now + timedelta(hours=hours)
    await db.execute(
        "INSERT INTO bet_links (token_hash, user_id, created_at, expires_at, version) "
        "VALUES (?, ?, ?, ?, ?)",
        (hashed, user_id, _iso(now), _iso(expires), NEW_VERSION),
    )
    log.debug("bet link %s made for %s", short(hashed), user_id)
    return token


async def lookup(db: Database, token: str, now: datetime) -> BetLink | None:
    """The live link of `token` (its draft and version, or its bet), or None:
    not a token, unknown, revoked or expired (`is_live`) all look alike."""
    if not TOKEN_SHAPE.fullmatch(token):
        return None
    row = await db.fetchone(
        "SELECT l.*, p.settled_at FROM bet_links l LEFT JOIN parlays p ON p.id = l.parlay_id "
        "WHERE l.token_hash = ?",
        (token_hash(token),),
    )
    if row is None:
        return None
    link = _link(row)
    if not is_live(bool(row["revoked"]), link.expires_at, _time(row["settled_at"]), now):
        return None
    return link


def _link(row: Row) -> BetLink:
    draft = Draft.from_json(row["slip"]) if row["slip"] is not None else None
    expires = _time(row["expires_at"])
    return BetLink(
        row["token_hash"], row["user_id"], draft, row["parlay_id"], expires, row["version"]
    )


async def save_draft(
    db: Database, token: str, draft: Draft | None, version: int, now: datetime
) -> int | Conflict:
    """Keep `draft` on the live draft link `token` if it is still at
    `version` (the one the draft was made on), in one UPDATE: the new version;
    else nothing is saved and the `Conflict` holds the link as it is now."""
    changed = await db.execute_count(
        "UPDATE bet_links SET slip = ?, version = version + 1 WHERE token_hash = ? "
        "AND version = ? AND revoked = 0 AND parlay_id IS NULL AND expires_at > ?",
        (_slip(draft), token_hash(token), version, _iso(now)),
    )
    if changed:
        return version + 1
    return Conflict(await lookup(db, token, now))


async def attach(
    db: Database,
    token: str,
    user_id: int,
    parlay_id: int,
    now: datetime,
    version: int,
) -> bool:
    """The bet `parlay_id` was placed from `user_id`'s live draft link `token`
    (from its draft at `version`): from now on the link
    shows that bet (its draft dropped, its lifetime the bet's: `expiry`).
    False when the link is no such draft (any more): already used for a bet,
    its draft changed since `version`, revoked, expired, deleted or someone
    else's."""
    hashed = token_hash(token)
    changed = await db.execute_count(
        "UPDATE bet_links SET parlay_id = ?, slip = NULL, expires_at = NULL, "
        "version = version + 1 WHERE token_hash = ? AND user_id = ? AND revoked = 0 "
        "AND parlay_id IS NULL AND expires_at > ? AND version = ?",
        (parlay_id, hashed, user_id, _iso(now), version),
    )
    if changed:
        log.debug("bet link %s now shows bet %s", short(hashed), parlay_id)
    return changed > 0


def claim(
    db: Database, token: str, user_id: int, version: int, now: datetime
) -> Callable[[int], Awaitable[bool]]:
    """Placing the draft `version` of `user_id`'s link `token`: the `claim`
    placing.Betting.place runs in the transaction storing the bet, attaching
    the bet to the link (`attach`). It refuses (and the bet isn't stored)
    when the link's draft changed or was placed since, by the panel or the
    page: one draft, one bet."""

    async def attach_bet(parlay_id: int) -> bool:
        return await attach(db, token, user_id, parlay_id, now, version)

    return attach_bet


async def link_placed(db: Database, user_id: int, parlay_id: int, now: datetime) -> str:
    """A new link of `user_id`'s bet `parlay_id`, just placed without one (a
    draft link's bet is attached to it as it is placed: `claim`)."""
    fresh = new_token()
    hashed = token_hash(fresh)
    await db.execute(
        "INSERT INTO bet_links (token_hash, user_id, parlay_id, created_at) VALUES (?, ?, ?, ?)",
        (hashed, user_id, parlay_id, _iso(now)),
    )
    log.debug("bet link %s made for bet %s", short(hashed), parlay_id)
    return fresh


async def revoke(db: Database, token: str) -> bool:
    """End a link now (it 404s from then on); False when there is none."""
    hashed = token_hash(token)
    changed = await db.execute_count(
        "UPDATE bet_links SET revoked = 1 WHERE token_hash = ? AND revoked = 0", (hashed,)
    )
    if changed:
        log.debug("bet link %s revoked", short(hashed))
    return changed > 0


async def revoke_drafts(db: Database, user_id: int) -> int:
    """Revoke `user_id`'s draft links (no bet placed from them): /bet makes
    a new one, so a member has one live draft link. Returns how many."""
    changed = await db.execute_count(
        "UPDATE bet_links SET revoked = 1 WHERE user_id = ? AND parlay_id IS NULL AND revoked = 0",
        (user_id,),
    )
    if changed:
        log.debug("revoked %d older draft links of %s", changed, user_id)
    return changed


def _escaped_unreserved(match: re.Match[str]) -> str:
    char = chr(int(match[1], 16))
    return char if char.isascii() and (char.isalnum() or char in "-._~") else match[0]


def _folded(text: str) -> str:
    """`text` as a browser reads its links, but for dot segments (`_resolved`):
    compatibility forms folded (NFKC, an ideographic full stop a dot),
    invisible format characters (a soft hyphen) dropped, unreserved
    characters unescaped (the page decodes a path), backslashes as slashes."""
    if not text.isascii():  # ASCII has nothing to fold (every log line goes through)
        text = unicodedata.normalize("NFKC", text).replace("\u3002", ".")
        text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    return re.sub(r"%([0-9A-Fa-f]{2})", _escaped_unreserved, text).replace("\\", "/")


_ABOVE = "/.."  # `_resolved_word`'s ".." with nothing to take along: no segment has a "/"


def _resolved_word(word: str) -> str:
    """`word` (no whitespace) with its dot segments resolved in one pass: a
    "/." or "/.." followed by "/" goes, ".." taking the segment before it
    along, unless that is the word's first or the host after "//" (a ".."
    above it just goes). Neither touches what follows "//" (a host)."""
    segments = word.split("/")
    last = len(segments) - 1
    kept = segments[:1]
    for n, segment in enumerate(segments[1:], 1):
        if n < last and segment == ".":
            if len(kept) >= 2 and kept[-1] == "":
                kept.append(segment)  # "//.": what follows "//" stays
            continue
        if n < last and segment == "..":
            host = len(kept) >= 3 and kept[-2] == ""
            if len(kept) >= 2 and kept[-1] not in ("", ".", _ABOVE) and not host:
                kept.pop()
            else:
                kept.append(_ABOVE)  # dropped at the end, the segment before it kept
            continue
        kept.append(segment)
    return "/".join(segment for segment in kept if segment != _ABOVE)


def _resolved(folded: str) -> str:
    """`_folded` text with its dot segments resolved (`_resolved_word`): its
    links spelled as a browser opens them. Linear in its length."""
    if "/." not in folded:
        return folded
    return "".join(_resolved_word(word) for word in re.split(r"(\s+)", folded))


def posted_tokens(text: str, public_url: str) -> list[str]:
    """The tokens of the bet links in `text`: a token-shaped segment after
    [web] public_url (any scheme, or none) or right after its host (a
    proxy address that differs from public_url's path), each once. Spelled
    as a browser opens it (`_folded`, `_resolved`): any port, a trailing dot
    on the host; another host ending in this one (notbets.example.com) isn't
    it. Without the host in it (most messages), no dot segment is resolved."""
    parts = urlsplit(public_url)  # http(s)://host[:port][/path] (config._public_url)
    if not parts.hostname:
        return []
    host = re.escape(parts.hostname)
    folded = _folded(text)
    if not re.search(host, folded, flags=re.IGNORECASE):
        return []
    path = rf"(?:{re.escape(parts.path)})?" if parts.path else ""
    pattern = (
        rf"(?<![\w.-]){host}\.?(?::\d*)?{path}"
        rf"/({TOKEN_SHAPE.pattern})(?![A-Za-z0-9_-])"
    )
    found = re.findall(pattern, _resolved(folded), flags=re.IGNORECASE)
    return list(dict.fromkeys(found))


def _shown_tokens(text: str, public_url: str) -> list[str]:
    """`posted_tokens` of `text` with its defanged dots ("[.]",
    vezina.services.defang) read as dots: a log line or #mod-log line
    shows a link defanged."""
    return posted_tokens(text.replace("[.]", "."), public_url)


def mask_tokens(text: str, public_url: str) -> str:
    """`text` with the token of each bet link in it (`posted_tokens`, defanged
    too) as TOKEN_MASK: for what shows or logs a message (moderation's
    reports and evidence, #mod-log, the journal, the logs: vezina.logs).
    Only the token goes, everything else is kept as written; a word holding
    a token spelled otherwise (escaped, say) is replaced whole, by
    `<host>/TOKEN_MASK`."""
    tokens = _shown_tokens(text, public_url) if public_url else []
    if not tokens:
        return text
    masked = text
    for token in tokens:
        masked = masked.replace(token, TOKEN_MASK)
    if not _shown_tokens(masked, public_url):
        return masked
    hidden = f"{urlsplit(public_url).hostname}/{TOKEN_MASK}"
    words = re.split(r"(\s+)", masked)  # a link never spans whitespace, even as browsed
    return "".join(hidden if _shown_tokens(word, public_url) else word for word in words)


_PATH_TOKEN = re.compile(rf"(?<![A-Za-z0-9_-])/{TOKEN_SHAPE.pattern}(?![A-Za-z0-9_-])")


def _holds_path_token(text: str) -> bool:
    return _PATH_TOKEN.search(_resolved(_folded(text))) is not None


def mask_path_tokens(text: str) -> str:
    """`text` (what the web server logs of a request: its request line, no
    host) with each token-shaped path segment as TOKEN_MASK, everything else
    kept as written; a word holding one spelled otherwise (escaped, say) is
    replaced whole, by `/TOKEN_MASK`."""
    masked = _PATH_TOKEN.sub(f"/{TOKEN_MASK}", text)
    if not _holds_path_token(masked):
        return masked
    words = re.split(r"(\s+)", masked)
    return "".join(f"/{TOKEN_MASK}" if _holds_path_token(word) else word for word in words)


@dataclass(frozen=True)
class RevokedLink:
    """A link `revoke_posted` turned off: whose, and the bet placed from it
    (None: a draft, /bet makes a new one)."""

    user_id: int
    parlay_id: int | None


async def revoke_posted(db: Database, token: str) -> RevokedLink | None:
    """Revoke the link of `token`, posted where others see it: whose it is
    (whether it was live or not), or None when there is no such link."""
    hashed = token_hash(token)
    row = await db.fetchone(
        "SELECT user_id, parlay_id FROM bet_links WHERE token_hash = ?", (hashed,)
    )
    if row is None:
        return None
    await revoke(db, token)
    return RevokedLink(row["user_id"], row["parlay_id"])


async def revoke_all(db: Database) -> int:
    """Revoke every live link; how many. With [web] off nothing turns off a
    link posted in the guild (cogs.web), so none outlives it."""
    return await db.execute_count("UPDATE bet_links SET revoked = 1 WHERE revoked = 0")


async def delete_dead(db: Database, now: datetime) -> int:
    """Delete the links no longer live (`is_live`): revoked, drafts past their
    end, and those of bets settled PLACED_DAYS ago. Returns how many."""
    settled_before = _iso(now - timedelta(days=PLACED_DAYS))
    return await db.execute_count(
        "DELETE FROM bet_links WHERE revoked = 1 OR expires_at <= ? OR parlay_id IN "
        "(SELECT id FROM parlays WHERE settled_at IS NOT NULL AND settled_at <= ?)",
        (_iso(now), settled_before),
    )
