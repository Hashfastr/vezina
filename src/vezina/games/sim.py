"""Game simulation for moderators: replay a real game through the live embeds.

Pure. `script` turns a finished game's play-by-play into the events a live
game channel would have posted, in order, without the catch-up rule (a real
channel follows along and never needs it). A play the NHL republished (same
fingerprint, see games.events) is one event: at its first position, with the
latest content, as the live channel's edited message would show it. The
/gamesim cog posts them.
"""

from __future__ import annotations

from vezina.games.events import GameEvent, classify
from vezina.nhl.models import PlayByPlay


def script(pbp: PlayByPlay) -> list[GameEvent]:
    """Every event the live channel posts for this game, in feed order."""
    events: dict[str, GameEvent] = {}  # fingerprint -> latest version, first position
    for play in pbp.plays:
        if (event := classify(play, pbp)) is not None:
            events[event.fingerprint] = event
    return list(events.values())


def banner(away: str, home: str, game_id: int, events: int) -> str:
    return (
        f"🧪 **Simulation** of {away} at {home} (game {game_id}): {events} live events. "
        "Not a live game; only moderators can see this channel."
    )
