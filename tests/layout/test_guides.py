"""vezina.layout.guides: each guide names only real commands of its channel's scope."""

import re

from discord import app_commands

from tests.scripts import load_script
from vezina import names
from vezina.config import Config, ParlaysConfig
from vezina.layout.guides import (
    HOCKEY_GENERAL,
    MODERATORS,
    MODERATORS_NO_BETTING,
    THE_BOOKS,
    THE_BOOKS_NO_BETTING,
    THE_BOOKS_NO_PROPS,
    all_guides,
    team_guide,
)
from vezina.layout.spec import build_spec
from vezina.nhl.teams import TEAMS, team
from vezina.services.text import EMBED_DESCRIPTION_MAX

# a command as guides write it: `/name` or `/group sub`
COMMAND = re.compile(r"`/([a-z-]+)(?: ([a-z-]+))?")
TEAM_ONLY = {"team", "teamgif", "gifs", "nominate"}


def app_commands_by_name() -> dict[str, set[str]]:
    """{top-level command: its subcommand names} across every cog module."""
    found: dict[str, set[str]] = {}
    for name, command in load_script("commands_yml").top_level_commands().items():
        subs = command.commands if isinstance(command, app_commands.Group) else []
        found[name] = {sub.name for sub in subs}
    return found


def mentioned(body: str) -> list[tuple[str, str]]:
    return [(m[1], m[2] or "") for m in COMMAND.finditer(body)]


def test_every_guide_mentions_only_existing_commands():
    known = app_commands_by_name()
    for guide in all_guides():
        for name, sub in mentioned(guide.body):
            assert name in known, (guide.channel, name)
            if known[name]:  # a group: the guide must name a real subcommand
                assert sub in known[name], (guide.channel, name, sub)


def test_hockey_general_has_no_team_commands():
    used = {name for name, _ in mentioned(HOCKEY_GENERAL.body)}
    assert used
    assert not used & TEAM_ONLY


def test_team_general_explains_team_moderators_and_lists_team_commands():
    guide = team_guide(team("TOR"))
    assert guide.channel == names.team_channel(team("TOR"), "general")
    assert "Team moderators" in guide.body
    used = {name for name, _ in mentioned(guide.body)}
    assert used >= TEAM_ONLY
    assert "stocks" not in used and "contract" not in used


# every member's betting command (vezina-l09); the moderators' /bet-void and
# /bet-status aren't for members
BETTING = {"odds", "props", "bet", "bets", "bet-history", "balance"}


def test_stocks_guide_is_about_stocks_and_betting():
    used = {name for name, _ in mentioned(THE_BOOKS.body)}
    assert used == {"stocks", "leaderboard"} | BETTING
    assert "`/leaderboard`: the top members by net worth, with their betting profit" in (
        THE_BOOKS.body.splitlines()
    )


def test_stocks_guide_without_betting_names_no_betting_command():
    """vezina-cdq: pinned while [parlays] enabled = false (no /bet, no /balance)."""
    guide = THE_BOOKS_NO_BETTING
    assert (guide.category, guide.channel) == (THE_BOOKS.category, THE_BOOKS.channel)
    assert {name for name, _ in mentioned(guide.body)} == {"stocks", "leaderboard"}
    assert "bet" not in guide.body.lower() and guide.body == guide.body.strip()
    assert "`/leaderboard`: the top members by net worth" in guide.body.splitlines()


def test_stocks_guide_without_props_names_every_other_betting_command():
    """Pinned while betting is on but player props can't be offered."""
    guide = THE_BOOKS_NO_PROPS
    assert (guide.category, guide.channel, guide.title) == (
        THE_BOOKS.category,
        THE_BOOKS.channel,
        THE_BOOKS.title,
    )
    used = {name for name, _ in mentioned(guide.body)}
    assert used == {"stocks", "leaderboard"} | BETTING - {"props"}
    assert "player" not in guide.body


def test_stocks_guides_point_at_the_bet_slip_panel():
    """vezina-90e: /bet, with or without player props; with them, the props
    line says they can be picked there too."""
    line = "`/bet`: fill a bet slip from menus (games, bets, odds), then place it"
    for guide in (THE_BOOKS, THE_BOOKS_NO_PROPS):
        assert line in guide.body.splitlines()
    assert "player props (pick them in `/bet`" in THE_BOOKS.body


def test_stocks_guides_say_how_legs_make_each_kind_of_bet():
    """vezina-l09: one leg is a game bet (or a player bet), another game makes a
    parlay; with player bets offered, player bets on the same game make a same
    game parlay (vezina-nna: it takes player bets, so only that guide says so)."""
    assert (
        "One leg is a game bet (or a player bet); add another game to make a parlay (one leg "
        "per game), which pays all its legs' odds multiplied and loses if any leg does. Or add "
        "player bets on the same game to make a same game parlay: one game bet plus player bets, "
        "one per player, its odds trimmed for each leg after the first."
    ) in " ".join(THE_BOOKS.body.split())
    assert "One leg is a game bet; add another game to make a parlay" in " ".join(
        THE_BOOKS_NO_PROPS.body.split()
    )
    assert "same game" not in THE_BOOKS_NO_PROPS.body


def test_stocks_topic_names_betting_only_while_parlays_are_enabled():
    def topic(config: Config) -> str:
        for category in build_spec(config).categories:
            for channel in category.channels:
                if channel.name == names.THE_BOOKS:
                    return channel.topic
        raise AssertionError("no #the-books")

    assert "/bet" not in topic(Config()) and "/balance" not in topic(Config())
    on = topic(Config(parlays=ParlaysConfig(enabled=True)))
    assert "/bet" in on and "/balance" in on


def test_each_guide_sits_in_its_spec_channel_once():
    spec = build_spec(Config())
    homes = {(cat.name, ch.name) for cat in spec.categories for ch in cat.channels}
    guides = all_guides()
    assert len({g.channel for g in guides}) == len(guides)
    for guide in guides:
        assert (guide.category, guide.channel) in homes
        assert guide.body == guide.body.strip()
        assert len(guide.body) < EMBED_DESCRIPTION_MAX
    assert len(guides) == 6 + len(TEAMS)


def test_every_spec_text_channel_has_a_one_sentence_topic():
    for category in build_spec(Config()).categories:
        for channel in category.channels:
            if channel.kind == "voice":
                assert channel.topic == ""
                continue
            assert channel.topic, channel.name
            assert channel.topic.endswith(".") and "\n" not in channel.topic, channel.topic
            assert len(channel.topic) <= 1024


def test_swear_jar_guide_says_to_tap_a_mismatched_reaction_twice():
    """A reaction and the role can drift apart (vezina-fse): tapping twice resyncs."""
    from vezina.layout.guides import SWEAR_JAR

    assert "If 🤬 doesn't match what you see, tap it twice." in SWEAR_JAR.body


def test_moderators_reference_names_the_betting_commands_only_with_betting():
    """vezina-gcm.5 (V-36): /bet-void and /bet-status, pinned only with
    [parlays] enabled (cogs.channel_guides pins MODERATORS_NO_BETTING otherwise)."""
    betting = {name for name, _ in mentioned(MODERATORS.body)}
    plain = {name for name, _ in mentioned(MODERATORS_NO_BETTING.body)}
    assert betting - plain == {"bet-void", "bet-status"}
    assert (MODERATORS_NO_BETTING.channel, MODERATORS_NO_BETTING.title) == (
        MODERATORS.channel,
        MODERATORS.title,
    )
