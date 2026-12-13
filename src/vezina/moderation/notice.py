"""The private note a member gets when Vezina acts on them by itself
(auto-moderation: a timeout, deleted messages). Pure.

It says what happened in plain words (never the matched word itself) and
points to /feedback, which reaches the moderators anonymously.
"""

from __future__ import annotations

from collections.abc import Iterable

FEEDBACK_HINT = "Think Vezina got it wrong? Tell the moderators with `/feedback` (anonymous)."

WHY = {
    "severe_word": "a word that isn't allowed here",
    "cross_channel_burst": "the same message in many channels (a hacked account?)",
    "executable_attachment": "a file type that isn't allowed (executables)",
    "phishing_domain": "a known scam link",
    "spam_rate": "posting too fast",
}


def action_notice(
    server: str, channel: str, detectors: Iterable[str], timeout_minutes: int, deleted: int
) -> str | None:
    """DM text, or None when nothing was done to the member."""
    did = []
    if deleted:
        did.append("removed your message" if deleted == 1 else f"removed {deleted} messages")
    if timeout_minutes:
        did.append(f"muted you for {timeout_minutes} min")
    if not did:
        return None
    reasons = [WHY[d] for d in dict.fromkeys(detectors) if d in WHY] or ["a rule break"]
    return (
        f"**{server}**: Vezina {' and '.join(did)} in {channel} for {', '.join(reasons)}. "
        f"A moderator will review it.\n{FEEDBACK_HINT}"
    )
