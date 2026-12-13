"""The private notes a member gets when Vezina acts on them by itself. Pure.

`action_notice`: a mute or quarantine (with deleted messages).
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

WHY = {
    "severe_word": "a word that isn't allowed here",
    "cross_channel_burst": "the same message in many channels (a hacked account?)",
    "channel_hop": "posting in many channels at once (a hacked account?)",
    "executable_attachment": "a file type that isn't allowed (programs)",
    "archive_attachment": "a file type that isn't allowed (archives)",
    "disguised_file": "a file that isn't what its name says",
    "dangerous_link": "a link to a program or archive download",
    "phishing_domain": "a known scam link",
    "spam_rate": "posting too fast",
}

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
}


def action_notice(
    server: str, channel: str, detectors: Iterable[str], timeout_minutes: int, deleted: int
) -> str | None:
    """DM text, or None when nothing was done to the member."""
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
    reasons = [WHY[d] for d in dict.fromkeys(detectors) if d in WHY] or ["a rule break"]
    hint = f"{HACKED_HINT}\n" if timeout_minutes >= LONG_MUTE_MINUTES else ""
    return (
        f"**{server}**: Vezina {' and '.join(did)} in {channel} for {', '.join(reasons)}. "
        f"A moderator will review it.\n{hint}{FEEDBACK_HINT}"
    )


def warning_notice(server: str, channel: str, detectors: Iterable[str]) -> str:
    """The warning for a removed (WARN) message."""
    detectors = list(dict.fromkeys(detectors))
    if "piracy_link" in detectors:
        return f"**{server}** ({channel}): {WARNINGS['piracy_link']}\n{FEEDBACK_HINT}"
    why = next((WARNINGS[d] for d in detectors if d in WARNINGS), "it broke a rule")
    return f"**{server}**: Vezina removed your message in {channel} because {why}.\n{FEEDBACK_HINT}"
