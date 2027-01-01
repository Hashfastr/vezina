"""The text macros: a member's message whose first word is one of MACROS'
words (any case) runs that macro; the rest of the message is ignored.

Most run a slash command for the member (`action`, carried out by
cogs.macros); the rest answer with a set text (Action.REPLY). The betting
ones (`betting`) work only with [parlays] enabled: otherwise their words are
ordinary text. commands.yml lists them all (scripts/commands_yml.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

DEPRECATED = "Deprecated command, please use /bet"
CANT_RETRACT = "Bets can't be retracted once placed. `/bets` shows yours."
USE_REPORT = (
    "To report a member, use `/report @user [message]`: only the moderators see it. "
    "Delete your message here, so the report stays between you and them."
)
USE_NEXTGAME = (
    "Use `/nextgame team` (like `/nextgame CHI`) for a team's next game, "
    "where to watch it and its event."
)


class Action(StrEnum):
    PERIOD = "period"  # /period, in the channel
    SCORE = "score"  # /score, in the channel
    UPDATES = "updates"  # /updates (turns the DM updates on or off)
    TV = "tv"  # /tv, in the channel
    BET = "bet"  # a button opening the clicker's own /bet panel
    BALANCE = "balance"  # /balance, by DM
    OPEN_BETS = "bets"  # /bets, by DM
    BET_HISTORY = "bet-history"  # /bet-history, by DM
    LEADERBOARD = "leaderboard"  # /leaderboard, in the channel
    REPLY = "reply"  # the macro's `reply`


@dataclass(frozen=True)
class Macro:
    words: tuple[str, ...]  # lowercase, "!" included
    action: Action
    description: str  # what it does, for commands.yml
    betting: bool = False  # only with [parlays] enabled
    reply: str = ""  # Action.REPLY's text


MACROS: tuple[Macro, ...] = (
    Macro(("!period",), Action.PERIOD, "/period, answered in the channel (game channels)"),
    Macro(("!score",), Action.SCORE, "/score's image, as a spoiler in the channel (game channels)"),
    Macro(
        ("!scoreupdates", "!updates", "!update"),
        Action.UPDATES,
        "/updates: the game's posts by DM (game channels)",
    ),
    Macro(("!tv",), Action.TV, "/tv, answered in the channel (game channels)"),
    Macro(
        ("!bet",),
        Action.BET,
        "A button that opens the clicker's own /bet slip",
        betting=True,
    ),
    Macro(("!bal", "!balance"), Action.BALANCE, "Your /balance by DM", betting=True),
    Macro(("!bets", "!placedbets"), Action.OPEN_BETS, "Your /bets by DM", betting=True),
    Macro(("!bethistory",), Action.BET_HISTORY, "Your /bet-history by DM", betting=True),
    Macro(("!leaderboard",), Action.LEADERBOARD, "/leaderboard, answered in the channel"),
    Macro(
        ("!allin", "!doubledown", "!rbet"),
        Action.REPLY,
        f'Replies "{DEPRECATED}"',
        betting=True,
        reply=DEPRECATED,
    ),
    Macro(
        ("!retractbet",),
        Action.REPLY,
        "Replies that bets can't be retracted once placed",
        betting=True,
        reply=CANT_RETRACT,
    ),
    Macro(("!report",), Action.REPLY, "Points to /report @user [message]", reply=USE_REPORT),
    Macro(("!nextgame",), Action.REPLY, "Points to /nextgame team", reply=USE_NEXTGAME),
)
BY_WORD: dict[str, Macro] = {word: macro for macro in MACROS for word in macro.words}


def find_macro(content: str, *, betting: bool) -> Macro | None:
    """The macro `content`'s first word names (any case), or None; a betting
    macro only with `betting` ([parlays] enabled)."""
    words = content.split(maxsplit=1)
    macro = BY_WORD.get(words[0].lower()) if words else None
    if macro is None or (macro.betting and not betting):
        return None
    return macro
