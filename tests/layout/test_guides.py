"""vezina.layout.guides: each guide names only real commands of its channel's scope."""

import importlib
import inspect
import pkgutil
import re

from discord import app_commands
from discord.ext import commands

from vezina import cogs, names
from vezina.config import Config, ParlaysConfig
from vezina.layout.guides import (
    HOCKEY_GENERAL,
    STOCKS_CHAT,
    STOCKS_CHAT_NO_BETTING,
    STOCKS_CHAT_NO_PROPS,
    all_guides,
    team_guide,
)
from vezina.layout.spec import build_spec
from vezina.nhl.teams import TEAMS, team

# a command as guides write it: `/name` or `/group sub`
COMMAND = re.compile(r"`/([a-z-]+)(?: ([a-z-]+))?")
TEAM_ONLY = {"team", "teamgif", "gifs", "nominate"}
EMBED_DESCRIPTION_MAX = 4096


def app_commands_by_name() -> dict[str, set[str]]:
    """{top-level command: its subcommand names} across every cog module."""
    found: dict[str, set[str]] = {}
    for info in pkgutil.iter_modules(cogs.__path__):
        module = importlib.import_module(f"{cogs.__name__}.{info.name}")
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, commands.Cog) and cls.__module__ == module.__name__:
                for command in cls.__cog_app_commands__:
                    subs = command.commands if isinstance(command, app_commands.Group) else []
                    found[command.name] = {sub.name for sub in subs}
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


def test_stocks_guide_is_about_stocks_and_betting():
    used = {name for name, _ in mentioned(STOCKS_CHAT.body)}
    assert used == {"stocks", "parlay", "balance"}
    # every member's /parlay command; the moderators' void and status aren't for members
    listed = {sub for name, sub in mentioned(STOCKS_CHAT.body) if name == "parlay"}
    assert listed == app_commands_by_name()["parlay"] - {"void", "status"}


def test_stocks_guide_without_betting_names_no_betting_command():
    """vezina-cdq: pinned while [parlays] enabled = false (no /parlay, no /balance)."""
    guide = STOCKS_CHAT_NO_BETTING
    assert (guide.category, guide.channel) == (STOCKS_CHAT.category, STOCKS_CHAT.channel)
    assert {name for name, _ in mentioned(guide.body)} == {"stocks"}
    assert "bet" not in guide.body.lower() and guide.body == guide.body.strip()
    assert STOCKS_CHAT.body.startswith(guide.body.rsplit("\n", 1)[0])  # the same stocks part


def test_stocks_guide_without_props_names_every_other_betting_command():
    """Pinned while betting is on but player props can't be offered."""
    guide = STOCKS_CHAT_NO_PROPS
    assert (guide.category, guide.channel, guide.title) == (
        STOCKS_CHAT.category,
        STOCKS_CHAT.channel,
        STOCKS_CHAT.title,
    )
    listed = {sub for name, sub in mentioned(guide.body) if name == "parlay"}
    assert listed == {sub for name, sub in mentioned(STOCKS_CHAT.body) if name == "parlay"} - {
        "props"
    }
    assert "player" not in guide.body and "balance" in guide.body


def test_stocks_topic_names_betting_only_while_parlays_are_enabled():
    def topic(config: Config) -> str:
        for category in build_spec(config).categories:
            for channel in category.channels:
                if channel.name == names.STOCKS_CHAT:
                    return channel.topic
        raise AssertionError("no #stocks-chat")

    assert "/parlay" not in topic(Config()) and "/balance" not in topic(Config())
    on = topic(Config(parlays=ParlaysConfig(enabled=True)))
    assert "/parlay" in on and "/balance" in on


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
