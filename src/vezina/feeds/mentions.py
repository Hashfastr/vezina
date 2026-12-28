"""Which teams a #news-feed post mentions, so cogs.feeds can forward it to each
team's `<slug>-feed` channel.

A team counts only when the post mentions its team role (the role named for
the team, as /setup names it; `<@&id>`, resolved in this server). A team's name
typed as text ("@Maple Leafs") doesn't count, nor a role mention from another
server (a followed announcement channel's webhook post), which doesn't resolve
here.
"""

from __future__ import annotations

from collections.abc import Iterable

from vezina.nhl.teams import TEAMS, Team

TEAMS_BY_ROLE_NAME = {t.name: t for t in TEAMS}


def mentioned_teams(role_names: Iterable[str]) -> list[Team]:
    """Teams whose role a post mentions (`role_names`: the names of the roles
    it mentions), in order, each once."""
    found: list[Team] = []
    for team in (TEAMS_BY_ROLE_NAME.get(n) for n in role_names):
        if team is not None and team not in found:
            found.append(team)
    return found
