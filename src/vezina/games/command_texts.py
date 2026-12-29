"""Texts the game-channel commands (/period, /score, /tv, /updates) share with
their !macros (cogs.macros): the pointer to the game channels when used
elsewhere."""

from __future__ import annotations

PERIOD_ELSEWHERE = "Run this in a game channel."
SCORE_ELSEWHERE = (
    "`/score` works in a game channel (they open before puck drop): it shows that "
    "game's score and every goal so far."
)
TV_ELSEWHERE = (
    "`/tv` works in a game channel (they open before puck drop): it shows where to "
    "watch that game. For any team's next game and where to watch it, use `/nextgame`."
)
UPDATES_ELSEWHERE = (
    "`/updates` works in a game channel (they open before puck drop): it DMs you that "
    "game's goals, power plays, periods and final."
)
