"""Which teams a #news post mentions, so cogs.feeds can forward it to each
team's `<slug>-feed` channel.

A team counts only when the post mentions its team role (the role named for
the team, as /setup names it; `<@&id>`, resolved in this server). A team's name
typed as text ("@Maple Leafs") doesn't count, nor a role mention from another
server (a followed announcement channel's webhook post), which doesn't resolve
here.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import discord

from vezina import names
from vezina.nhl.teams import BY_NAME, Team


def is_news_channel(channel: Any) -> bool:
    """The live #news text channel (or still under a former name, /setup hasn't
    renamed it yet): not a parked namesake, nor a thread (a thread titled news
    anywhere is no #news)."""
    return (
        isinstance(channel, discord.TextChannel)
        and channel.name in (names.NEWS, *names.FORMER_NAMES[names.NEWS])
        and not names.is_parked_category(getattr(channel.category, "name", None))
    )


def mentioned_teams(role_names: Iterable[str]) -> list[Team]:
    """Teams whose role a post mentions (`role_names`: the names of the roles
    it mentions), in order, each once."""
    found: list[Team] = []
    for team in (BY_NAME.get(n) for n in role_names):
        if team is not None and team not in found:
            found.append(team)
    return found
