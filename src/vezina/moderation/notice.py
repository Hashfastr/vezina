"""The private notes a member gets when Vezina acts on them by itself. Pure.

`action_notice`: a mute or quarantine (with deleted messages); a quarantine
for an unsafe link gets `link_quarantine_notice` instead, and a shorter mute
for one (quoted in code or defanged, or reposted) asks to describe it instead.
`warning_notice`: a WARN, the message was removed and why.

Both say what happened in plain words (never the matched word itself) and
point to /feedback, which reaches the moderators anonymously, to dispute it.
"""

from __future__ import annotations

from collections.abc import Iterable

FEEDBACK_HINT = "Think Vezina got it wrong? Dispute it with `/feedback` (anonymous)."
# quarantine (security) mutes: the usual cause is a hijacked account
HACKED_HINT = "Didn't post it? Your account may be hacked: change your password, turn on 2FA."
LONG_MUTE_MINUTES = 7 * 24 * 60  # a mute this long is a quarantine
# a mute for a link short of quarantine: quoted (code, defanged) or reposted
QUOTED_LINK_HINT = (
    "Warning others about a bad link? Thanks! Please describe it without the link "
    "itself, even in code or defanged."
)

WHY = {
    "severe_word": "a word that isn't allowed here",
    "cross_channel_burst": "the same message in many channels (a hacked account?)",
    "channel_hop": "posting in many channels at once (a hacked account?)",
    "executable_attachment": "a file type that isn't allowed (programs)",
    "archive_attachment": "a file type that isn't allowed (archives)",
    "disguised_file": "a file that isn't what its name says",
    "dangerous_link": "a link to a program or archive download",
    "phishing_domain": "a known scam link",
    "malicious_link": "a link virus scanners flag as unsafe",
    "banned_link": "a link known to be unsafe",
    "discord_lookalike": "a fake Discord link (a common scam)",
    "spam_rate": "posting too fast",
}

# quarantines for one of these get the link notice: the link itself is the danger
LINK_DETECTORS = frozenset(
    {"phishing_domain", "dangerous_link", "malicious_link", "banned_link", "discord_lookalike"}
)

# WARN: what the member is told, by detector (first match wins)
WARNINGS = {
    "piracy_link": (
        "Please do not post piracy links in this chat, it's verboten. If you would like "
        "to help others get around terrible blackouts either DM them or shyly point them "
        'to the piracy subreddit, e.g. "I think reddit might be able to help with that"'
    ),
    "pg13_word": "it used language that isn't allowed here (we keep it PG-13)",
    "excess_cussing": "it had a lot of swearing (we keep it PG-13)",
    "vertical_spam": "it had too many line breaks; please keep messages compact",
    "too_many_links": (
        "it had more links than can be checked (over 200, or a link carrying several "
        "others); please post fewer"
    ),
    # vezina.moderation.virustotal.MESSAGE_LINKS_MAX new links in one message
    "link_flood": (
        "it had more new links than can be checked at once (over 20); please post fewer "
        "in one message"
    ),
}


def action_notice(
    server: str, channel: str, detectors: Iterable[str], timeout_minutes: int, deleted: int
) -> str | None:
    """DM text, or None when nothing was done to the member."""
    detectors = list(dict.fromkeys(detectors))
    if timeout_minutes >= LONG_MUTE_MINUTES and LINK_DETECTORS.intersection(detectors):
        return link_quarantine_notice(server, channel)
    did = []
    if deleted:
        did.append("removed your message" if deleted == 1 else f"removed {deleted} messages")
    if timeout_minutes:
        if timeout_minutes >= LONG_MUTE_MINUTES:
            did.append("muted you until a moderator reviews it")
        else:
            did.append(f"muted you for {timeout_minutes} min")
    if not did:
        return None
    reasons = [WHY[d] for d in detectors if d in WHY] or ["a rule break"]
    if timeout_minutes >= LONG_MUTE_MINUTES:
        hint = f"{HACKED_HINT}\n"
    elif LINK_DETECTORS.intersection(detectors):
        hint = f"{QUOTED_LINK_HINT}\n"
    else:
        hint = ""
    return (
        f"**{server}**: Vezina {' and '.join(did)} in {channel} for {', '.join(reasons)}. "
        f"A moderator will review it.\n{hint}{FEEDBACK_HINT}"
    )


def link_quarantine_notice(server: str, channel: str) -> str:
    """A link the member posted was flagged as unsafe: kind, not accusing, and
    never the link itself."""
    return (
        f"**{server}**: Hi! A link you posted in {channel} was flagged as unsafe "
        "(a scam or malware site), so Vezina removed it and paused your chatting "
        "until a moderator takes a look. This is a safety precaution, not a punishment.\n"
        "If you didn't post that link, your account may be compromised: change your "
        "Discord password, turn on two-factor authentication (2FA), and log out of "
        "other sessions (Settings > Devices).\n"
        "Want to explain what happened? Use `/feedback` to reach the moderators "
        "(it's anonymous, so include your username)."
    )


def warning_notice(server: str, channel: str, detectors: Iterable[str]) -> str:
    """The warning for a removed (WARN) message."""
    detectors = list(dict.fromkeys(detectors))
    if "piracy_link" in detectors:
        return f"**{server}** ({channel}): {WARNINGS['piracy_link']}\n{FEEDBACK_HINT}"
    why = next((WARNINGS[d] for d in detectors if d in WARNINGS), "it broke a rule")
    return f"**{server}**: Vezina removed your message in {channel} because {why}.\n{FEEDBACK_HINT}"
