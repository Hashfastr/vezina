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
`/swearers`: who swears the most (everyone sees the answer)
`/feedback`: an anonymous note to the moderators

Game channels open before puck drop; `/period` there shows the clock and score. \
Stock trading lives in {#stocks-chat}.""",
)

_STOCKS = """\
Trade fake points on team stocks. A team's price follows its standings points \
(the lowest team is 1); everyone starts with 100 points, and a team can't be \
traded while its game is on. Every chart: {#tickers}.

**Stocks**
`/stocks buy` · `/stocks sell` (all your shares if no amount)
`/stocks portfolio`: your cash, shares and net worth
`/stocks leaderboard`: the top traders
`/stocks chart`: a team's price chart (only you see it)"""


def _betting(props: bool) -> str:
    """The guide's betting part; player props only when they are offered."""
    picks = (
        "moneyline, puck line or total, or a player's goals, points, shots or saves (player props)"
        if props
        else "moneyline, puck line or total"
    )
    counted = (
        "Overtime and shootouts count; a player's stats count overtime but not the "
        "shootout, and a player who doesn't play voids his leg."
        if props
        else "Overtime and shootouts count."
    )
    props_line = (
        "`/parlay props`: a game's player props (pick them in `/parlay bet`)\n" if props else ""
    )
    # a same game parlay (vezina-nna) takes player bets: none without props
    same_game = (
        " A same game parlay (in `/parlay bet`) combines one game's bets instead: one game "
        "bet plus player bets, one per player, its odds trimmed for each leg after the first."
        if props
        else ""
    )
    return f"""

**Betting** (the same points)
Bet on NHL games before puck drop: {picks}. One leg is a single; two or more \
(one per game) make a parlay, which pays all its legs' odds multiplied and loses \
if any leg does.{same_game} {counted}
`/parlay odds`: the next games' odds
{props_line}`/parlay bet`: fill a bet slip from menus (games, bets, odds), then place it
`/parlay open` · `/parlay history`: your bets and your record
`/parlay leaderboard`: the top bettors by profit
`/balance`: your cash, shares and open bets in one place
Add `public: True` to show everyone the answer (or your bet slip)."""


STOCKS_CHAT = Guide(
    names.STOCKS,
    names.STOCKS_CHAT,
    "Stocks and betting: channel guide",
    _STOCKS + _betting(props=True),
)

# #stocks-chat's guide while betting is on but player props can't be offered
# (no [odds] prop_markets or no Odds API key; cogs.channel_guides pins it
# instead of STOCKS_CHAT): /parlay props would only say they aren't offered
STOCKS_CHAT_NO_PROPS = Guide(
    names.STOCKS,
    names.STOCKS_CHAT,
    STOCKS_CHAT.title,
    _STOCKS + _betting(props=False),
)

# #stocks-chat's guide while [parlays] enabled is false: no betting commands
# exist to point at (cogs.channel_guides pins it instead of STOCKS_CHAT)
STOCKS_CHAT_NO_BETTING = Guide(
    names.STOCKS,
    names.STOCKS_CHAT,
    "Stocks: channel guide",
    _STOCKS + "\nAdd `public: True` to show everyone the answer.",
)

NEWS_FEED = Guide(
    names.NEWS,
    names.NEWS_FEED,
    "News feed: channel guide",
    """\
NHL news headlines, posted by the bot.

`/newsfeed leave` hides this channel; `/newsfeed join` brings it back.""",
)

SWEAR_JAR = Guide(
    names.COMMUNITY,
    names.SWEAR_JAR,
    "Swear jar: channel guide",
    """\
One line each time a member swears: who, where, when and their total. Never the word. \
Everyone's swearing is counted, whether or not they see this channel.

`/swearers`: the top swearers, or `word:` for one word (everyone sees the answer)
Remove your 🤬 in {#role-select} to hide this channel; react with 🤬 there to bring it back.
If 🤬 doesn't match what you see, tap it twice.""",
)

WOMEN_IN_HOCKEY = Guide(
    names.SPECIAL_ZONES,
    names.WOMEN_IN_HOCKEY,
    "Women in Hockey: channel guide",
    """\
A space for women hockey fans.

The moderators give the Women in Hockey role that shows this channel: ask one to \
join or leave.""",
)

MODERATORS = Guide(
    names.STAFF,
    names.MODERATORS,
    "Moderator command reference",
    """\
**Members**
`/skrum`: move up to 5 members' last 5 minutes to {#skrum}, muting them where they were
`/exile add` · `/exile list`; let someone out by taking the Exiled role off them \
(one listed in config.toml gets it back: take their ID out of `[exile] user_ids`)
Gender (Male, Female, Unspecified) and Women in Hockey: give or take the roles by hand; \
the bot remembers a gender role you give

**Team moderators**
`/teammod appoint` · `/teammod remove` · `/teammod veto` · `/teammod list`

**Content**
`/wordlist add` · `/wordlist remove` · `/wordlist check`
`/links add` · `/links remove` · `/links list`: links quarantined on sight
`/feed add` · `/feed remove` · `/feed list` · `/feed backfill`
`/post`: publish or update the announcement or rules

**Bot**
`/refresh`: run the periodic updates now (standings, tickers, games, feeds)
`/change-log`: what changed in Vezina since the last release
Archive a channel: drag it into the Archive category and sync its permissions""",
)


def all_guides() -> tuple[Guide, ...]:
    """Every guide /setup pins, one per channel."""
    return (
        HOCKEY_GENERAL,
        STOCKS_CHAT,
        NEWS_FEED,
        SWEAR_JAR,
        WOMEN_IN_HOCKEY,
        MODERATORS,
        *(team_guide(t) for t in TEAMS),
    )
