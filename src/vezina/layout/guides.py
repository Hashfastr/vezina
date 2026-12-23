"""Pinned channel guides: what a channel is for and the commands that fit it.

`/setup` posts each guide as an embed in its channel and pins it
(cogs.channel_guides). A guide lists only the commands of its channel's scope:
team commands in a team's general channel, league-wide ones in #hockey-general,
trading in #stocks-chat. Bodies may name channels as `{#name}`, which the cog
turns into links (vezina.posts.link_channels). Channels without commands of
their own (chat, read-only boards, logs) get no guide: their topic says it all.
"""

from __future__ import annotations

from dataclasses import dataclass

from vezina import names
from vezina.nhl.teams import TEAMS, Team

COLOUR = 0x0B1F3A


@dataclass(frozen=True)
class Guide:
    category: str
    channel: str
    title: str
    body: str  # embed description (Discord markdown, `{#channel}` links)


def team_guide(team: Team) -> Guide:
    """The team's general channel: team moderators, then the team's commands."""
    fans = team.common_name
    body = f"""\
Everything {fans}: game talk, trades, rumours.

**Team moderators** are {fans} fans elected by their fellow fans: anyone can \
`/nominate` a fellow fan, and the poll posted here closes at midnight the day \
after it opens, counting only established {fans} fans. Team moderators can mute \
and purge in this category and choose the team's game GIFs (server moderators \
approve them).

**Commands** (answers only you see)
`/schedule`: the next 5 {fans} games
`/ticker`: the {fans} stock chart
`/gifs`: the team's current game GIFs
`/nominate`: nominate a fan as team moderator

**Team moderators**
`/team mute` · `/team unmute` · `/team purge`
`/teamgif set` · `/teamgif reset`"""
    return Guide(
        names.team_category(team),
        names.team_channel(team, "general"),
        f"{team.name}: channel guide",
        body,
    )


HOCKEY_GENERAL = Guide(
    names.HOCKEY,
    names.GENERAL,
    "Hockey general: channel guide",
    """\
League-wide hockey talk. Your team's own channels open once you pick it in {#team-select}.

**Commands**
`/schedule`: every game in the next 2 days (only you see it)
`/contract`: a player's contract, cap hit, term and clauses
`/newsfeed join`: show the NHL news feed channel
`/women-in-hockey join`: the women fans' space
`/feedback`: an anonymous note to the moderators

Game channels open before puck drop; `/period` there shows the clock and score. \
Stock trading lives in {#stocks-chat}.""",
)

STOCKS_CHAT = Guide(
    names.STOCKS,
    names.STOCKS_CHAT,
    "Stocks: channel guide",
    """\
Trade fake points on team stocks. A team's price follows its standings points \
(the lowest team is 1); everyone starts with 100 points, and a team can't be \
traded while its game is on. Every chart: {#tickers}.

**Commands**
`/stocks buy` · `/stocks sell` (all your shares if no amount)
`/stocks portfolio`: your cash, shares and net worth
`/stocks leaderboard`: the top traders
`/stocks prices`: every team's price
`/stocks chart` or `/ticker`: a team's price chart (only you see it)""",
)

NEWS_FEED = Guide(
    names.NEWS,
    names.NEWS_FEED,
    "News feed: channel guide",
    """\
NHL news headlines, posted by the bot.

`/newsfeed leave` hides this channel; `/newsfeed join` brings it back.""",
)

WOMEN_IN_HOCKEY = Guide(
    names.SPECIAL_ZONES,
    names.WOMEN_IN_HOCKEY,
    "Women in Hockey: channel guide",
    """\
A space for women hockey fans.

`/women-in-hockey leave` hides this channel; `/women-in-hockey join` brings it back. \
Profile gender wrong? `/gender-request` asks the moderators.""",
)

MODERATORS = Guide(
    names.STAFF,
    names.MODERATORS,
    "Moderator command reference",
    """\
**Members**
`/skrum`: move up to 5 members' last 5 minutes to {#skrum}, muting them where they were
`/archive`: archive a channel
`/exile add` · `/exile remove` · `/exile list`

**Team moderators**
`/teammod appoint` · `/teammod remove` · `/teammod veto` · `/teammod list`

**Content**
`/wordlist add` · `/wordlist remove` · `/wordlist check`
`/linkban add` · `/linkban remove` · `/linkban list`: links quarantined on sight
`/feed add` · `/feed remove` · `/feed list` · `/feed backfill`
`/post`: publish or update the announcement or rules

**Bot**
`/refresh`: run the periodic updates now
`/change-log`: what changed in Vezina since the last release
`/standings refresh` · `/game open`
`/gamesim start` · `/gamesim stop` · `/gamesim clear` (in {#game-sim})""",
)


def all_guides() -> tuple[Guide, ...]:
    """Every guide /setup pins, one per channel."""
    return (
        HOCKEY_GENERAL,
        STOCKS_CHAT,
        NEWS_FEED,
        WOMEN_IN_HOCKEY,
        MODERATORS,
        *(team_guide(t) for t in TEAMS),
    )
