"""#role-select: pure logic for the opt-in role message (cogs.role_select).

One bot message lists the opt-in roles; reacting with a role's emoji gives
the role, removing the reaction takes it off. Any number may be held at once.
The table is `opt_in_roles`: add a row to offer another role (at most
MAX_REACTIONS, Discord's limit of distinct reactions on a message). Emojis
are Unicode and compared by their string. The message is stored under KV_KEY
as a "channel_id:message_id" ref (vezina.services.refs).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from vezina.config import RolesConfig

KV_KEY = "role_select"
MAX_REACTIONS = 20
TITLE = "Pick your roles"
INTRO = "React to pick a role; remove your reaction to drop it. Pick as many as you like."


@dataclass(frozen=True)
class OptInRole:
    emoji: str  # Unicode emoji
    role: str  # role name (from [roles])
    description: str  # one line; `{#channel}` becomes a link (vezina.posts.link_channels)


def opt_in_roles(roles: RolesConfig) -> tuple[OptInRole, ...]:
    """The roles #role-select offers, in display and reaction order."""
    return (
        OptInRole("🤬", roles.swear_jar, "see {#swear-jar}, the live feed of who swore"),
        OptInRole("💰", roles.gambling, "see {#the-books} and {#tickers}"),
    )


def description(entries: Iterable[OptInRole]) -> str:
    """Embed text: the intro, then one `emoji **Role**: description` line per role."""
    lines = "\n".join(f"{e.emoji} **{e.role}**: {e.description}" for e in entries)
    return f"{INTRO}\n\n{lines}"


def entry_for(entries: Iterable[OptInRole], emoji: object) -> OptInRole | None:
    """The opt-in role a reaction's emoji picks, or None (a custom emoji's
    string is `<:name:id>`, never a table emoji)."""
    shown = str(emoji)
    return next((e for e in entries if e.emoji == shown), None)


def reaction_repairs(
    entries: Iterable[OptInRole], present: Iterable[object]
) -> tuple[list[str], list[object]]:
    """What /setup fixes on the message, given the emojis reacted on it: the
    table emojis to add (in table order) and the other reactions to clear."""
    entries, present = tuple(entries), tuple(present)
    shown = {str(e) for e in present}
    missing = [e.emoji for e in entries if e.emoji not in shown]
    stray = [e for e in present if entry_for(entries, e) is None]
    return missing, stray
