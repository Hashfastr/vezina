import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from tests.fakes import fake_guild, fake_interaction, fake_member, fake_role, invoke
from tests.seed import rows_naming, seed_everything
from vezina.cogs import debug
from vezina.cogs import parlays as parlays_mod
from vezina.cogs.moderation import COG_NAME as MODERATION_COG
from vezina.config import Config
from vezina.exile import store as exile_store
from vezina.moderation.linkbans import LinkBans
from vezina.onboarding import store as profiles
from vezina.onboarding.flow import Profile
from vezina.parlays import example
from vezina.parlays import store as parlays_store
from vezina.parlays.rules import (
    ANYTIME_GOAL,
    LOST,
    MONEYLINE,
    OPEN,
    WON,
    YES,
    Leg,
    Selection,
    Slip,
)
from vezina.parlays.store import PlacedLeg
from vezina.stocks import market
from vezina.stocks import store as stocks

CFG = Config()
R = CFG.roles
DEBUG_CFG = replace(CFG, bot=replace(CFG.bot, debug=True))


async def loaded_commands(config: Config) -> set[str]:
    bot: Any = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    bot.config = config
    await debug.setup(bot)
    return {c.name for c in bot.tree.get_commands()}


async def test_debug_off_registers_no_command():
    assert CFG.bot.debug is False
    assert "debug" not in await loaded_commands(CFG)


async def test_debug_on_registers_its_commands():
    assert "debug" in await loaded_commands(DEBUG_CFG)
    assert [c.name for c in debug.Debug.group.commands] == [
        "wipe-user",
        "give-points",
        "settle-example",
    ]


MANAGED = (R.minor, R.female, R.women_in_hockey, R.news, R.team_moderator, "Toronto Maple Leafs")


@pytest.fixture
async def env(db):
    roles = [fake_role(name, i) for i, name in enumerate((R.unverified, *MANAGED, "Booster"), 1)]
    guild = fake_guild(roles=roles)
    by_name = {r.name: r for r in roles}
    member = fake_member(42, guild=guild, roles=[by_name[n] for n in (*MANAGED, "Booster")])
    member.is_timed_out = MagicMock(return_value=True)
    moderator = fake_member(9, guild=guild, perms=discord.Permissions(manage_guild=True))
    guild.members = [member, moderator]
    guild.get_channel = MagicMock(return_value=None)  # mutes in channels since deleted
    journal = MagicMock()
    bot: Any = SimpleNamespace(
        db=db,
        config=DEBUG_CFG,
        journal=journal,
        get_cog=lambda _: None,
        fetch_user=AsyncMock(),
        link_bans=LinkBans(),
    )
    return SimpleNamespace(
        bot=bot, cog=debug.Debug(bot), guild=guild, member=member, moderator=moderator
    )


def user_of(member) -> Any:
    return SimpleNamespace(id=member.id, bot=False, mention=member.mention)


async def test_wipe_user_clears_the_database_resets_roles_and_logs(env):
    await seed_everything(env.bot.db, 42)
    await seed_everything(env.bot.db, 7)
    others = await rows_naming(env.bot.db, 7)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))

    # all that is left is the blank profile a join creates (onboarding.gate.admit)
    # and the open nomination they made (someone else's election)
    assert await rows_naming(env.bot.db, 42) == {"user_profile": 1, "nominations": 1}
    assert await profiles.get_profile(env.bot.db, 42) == Profile(42)
    assert await rows_naming(env.bot.db, 7) == others
    # every role the bot manages is off, Unverified on, others kept
    assert {r.name for r in env.member.roles} == {R.unverified, "Booster"}
    env.member.timeout.assert_awaited_once()  # the quarantine's timeout ends
    reply = inter.sent[-1][0]
    assert "sent back to onboarding" in reply and "user_profile: 1" in reply
    assert "nominations: 1" in reply and "Couldn't undo" not in reply
    kind, data = env.bot.journal.write.call_args.args[0], env.bot.journal.write.call_args.kwargs
    assert kind == "debug_wipe" and data["user_id"] == 42 and data["by"] == 9
    assert "wiped <@42>" in data["line"] and data["tables"]["user_profile"] == 1


async def test_wipe_user_refreshes_the_exile_and_link_ban_caches(env):
    await seed_everything(env.bot.db, 42)
    await exile_store.load_cache(env.bot.db)
    await env.bot.link_bans.load(env.bot.db)
    assert exile_store.cached_is_exiled(env.bot.db, 42) is True
    assert [b.banned_by for b in env.bot.link_bans.list()] == [42]
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    # the interaction gate lets them through to onboarding again
    assert exile_store.cached_is_exiled(env.bot.db, 42) is False
    assert [b.banned_by for b in env.bot.link_bans.list()] == [None]
    assert [a.allowed_by for a in env.bot.link_bans.list_allowed()] == [None]


async def test_wipe_user_drops_their_queued_link_checks_first(env):
    order: list[str] = []

    async def drop(user_id: int) -> dict:
        order.append(f"drop {user_id}")
        return {}

    async def wipe(db, user_id: int) -> dict:
        order.append("wipe")
        return {}

    # not a Moderation: the loaded cog's class isn't the one debug could import
    moderation = SimpleNamespace(drop_link_checks=AsyncMock(side_effect=drop))
    env.bot.get_cog = MagicMock(return_value=moderation)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    with patch.object(debug, "wipe_user", side_effect=wipe):
        await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    env.bot.get_cog.assert_any_call(MODERATION_COG)
    assert order == ["drop 42", "wipe"]  # none written back after the wipe


async def test_wipe_user_of_someone_not_in_the_server(env):
    await seed_everything(env.bot.db, 500)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    ghost = SimpleNamespace(id=500, bot=False, mention="<@500>")
    await invoke(env.cog.wipe_user, env.cog, inter, ghost)
    assert await rows_naming(env.bot.db, 500) == {"nominations": 1}  # the open one they made
    assert await profiles.get_profile(env.bot.db, 500) is None
    assert "not in the server" in inter.sent[-1][0]


async def test_wipe_user_with_nothing_stored(env):
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    assert "held nothing" in inter.sent[-1][0]
    assert R.unverified in {r.name for r in env.member.roles}


async def test_wipe_user_refuses_bots(env):
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, SimpleNamespace(id=3, bot=True))
    assert "Bots" in inter.sent[-1][0]


def muted_channel(channel_id: int) -> Any:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.overwrites_for = MagicMock(
        return_value=discord.PermissionOverwrite(send_messages=False, add_reactions=False)
    )
    channel.set_permissions = AsyncMock()
    return channel


async def test_wipe_user_lifts_mute_overwrites_and_lists_failures(env):
    lifted, refused = muted_channel(5), muted_channel(6)
    refused.set_permissions.side_effect = discord.Forbidden(MagicMock(status=403), "Missing Access")
    env.guild.get_channel = MagicMock(side_effect={5: lifted, 6: refused}.get)
    for channel_id in (5, 6):
        await env.bot.db.execute(
            "INSERT INTO channel_mutes (channel_id, user_id, expires_at) VALUES (?, 42, ?)",
            (channel_id, "2099-01-01T00:00:00+00:00"),
        )
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.wipe_user, env.cog, inter, user_of(env.member))
    lifted.set_permissions.assert_awaited_once()
    assert lifted.set_permissions.await_args.args[0] is env.member
    reply = inter.sent[-1][0]
    assert "Couldn't undo in Discord" in reply and "/skrum mute in <#6>" in reply
    assert await rows_naming(env.bot.db, 42) == {"user_profile": 1}  # rows go regardless


# ---- /debug give-points ----------------------------------------------------


async def test_give_points_adds_and_takes_away_never_below_zero_and_logs(env):
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.give_points, env.cog, inter, env.member, 400)
    assert inter.sent[-1][0] == f"<@42>'s cash: +400 points, now {market.STARTING + 400}."
    assert inter.sent[-1][1]["ephemeral"] is True
    taken = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.give_points, env.cog, taken, env.member, -10_000)
    assert taken.sent[-1][0] == f"<@42>'s cash: -{market.STARTING + 400} points, now 0."
    row = await env.bot.db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = 42")
    assert row["cash"] == 0
    logged = [c for c in env.bot.journal.write.call_args_list if c.args[0] == "debug_give_points"]
    assert [(c.kwargs["amount"], c.kwargs["change"], c.kwargs["cash"]) for c in logged] == [
        (400, 400, market.STARTING + 400),
        (-10_000, -(market.STARTING + 400), 0),
    ]
    assert logged[0].kwargs["user_id"] == 42 and logged[0].kwargs["by"] == 9
    assert "changed <@42>" in logged[0].kwargs["line"] and "+400 points" in logged[0].kwargs["line"]


async def test_give_points_refuses_bots(env):
    robot = fake_member(77, guild=env.guild, bot=True)
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.give_points, env.cog, inter, robot, 10)
    assert inter.sent[-1][0] == "Bots have no cash."
    env.bot.journal.write.assert_not_called()


# ---- /debug settle-example --------------------------------------------------

NOW = datetime.now(UTC)
FIRST = example.example_game(example.EXAMPLE_GAME_ID)
ASHBY = 999_905  # DEBUG's star (vezina.parlays.example)


def example_leg(selection: Selection, odds_milli: int = 2000, game=None) -> Leg:
    game = game or FIRST
    return Leg(
        game_id=game.game_id,
        away=game.away,
        home=game.home,
        start=example.start(game, NOW),
        selection=selection,
        odds_milli=odds_milli,
        bookmaker=example.BOOKMAKER,
        priced_at=NOW,
        provider=example.PROVIDER,
        event_id=game.event_id,
    )


HOME_ML = Selection(MONEYLINE, example.HOME)
ASHBY_SCORES = Selection(ANYTIME_GOAL, YES, None, ASHBY, "Connor Ashby")


@pytest.fixture
def betting_env(env):
    """env with betting on: the Parlays cog (its NHL and odds never used)."""
    slip_message = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(
        get_partial_message=lambda _: slip_message,
        send=AsyncMock(return_value=SimpleNamespace(id=5000)),  # a public bet's outcome
    )
    owner = SimpleNamespace(send=AsyncMock())
    env.bot.nhl = SimpleNamespace(landing=AsyncMock(side_effect=AssertionError("no NHL call")))
    env.bot.get_partial_messageable = lambda _: channel
    env.bot.get_user = lambda _: owner
    parlays_cog = parlays_mod.Parlays(env.bot, odds=cast(Any, SimpleNamespace(close=AsyncMock())))
    env.bot.get_cog = lambda name: parlays_cog if name == "Parlays" else None
    env.slip_message, env.owner, env.slip_channel = slip_message, owner, channel
    return env


async def place(db, *legs: Leg, user_id: int = 42, stake: int = 10, public: bool = False):
    await stocks.account(db, user_id)
    placed = await parlays_store.place(db, user_id, Slip(legs, stake), max_open=10, at=NOW)
    if public:
        await parlays_store.set_message(db, placed.id, 77, 900)
    return placed


async def settle_example(
    env, away: int, home: int, props: str = "random", game: str = debug.ALL_GAMES
) -> str:
    inter = fake_interaction(user=env.moderator, guild=env.guild, client=env.bot)
    await invoke(env.cog.settle_example, env.cog, inter, away, home, props, game)
    return inter.sent[-1][0]


async def test_settle_example_needs_betting(env):
    assert await settle_example(env, 2, 3) == debug.BETTING_OFF


async def test_settle_example_with_nothing_open(betting_env):
    assert await settle_example(betting_env, 2, 3) == debug.NOTHING_OPEN
    betting_env.bot.journal.write.assert_not_called()


async def test_settle_example_pays_through_the_normal_settlement(betting_env):
    db = betting_env.bot.db
    single = await place(db, example_leg(HOME_ML), public=True)
    prop = await place(db, example_leg(ASHBY_SCORES, 3000))
    sgp = await place(db, example_leg(HOME_ML), example_leg(ASHBY_SCORES, 3000), user_id=43)
    reply = await settle_example(betting_env, 2, 3, "all")
    assert reply == (
        f"Final: EXAMPLE 2 @ DEBUG 3. 4 legs graded (4 won) on bets "
        f"#{single.id}, #{prop.id}, #{sgp.id}."
    )
    paid = [await parlays_store.get(db, p.id) for p in (single, prop, sgp)]
    assert [(p.status, p.payout) for p in paid if p] == [(WON, 20), (WON, 30), (WON, 60)]
    betting_env.slip_message.edit.assert_awaited_once()  # the public slip shows the result
    posted = betting_env.slip_channel.send.await_args  # and gets its outcome as a reply
    betting_env.slip_channel.send.assert_awaited_once()
    assert posted.args == (f"<@42> won: game bet #{single.id} paid 20 points (+10).",)
    assert posted.kwargs["reference"].message_id == 900
    assert posted.kwargs["mention_author"] is False
    assert betting_env.owner.send.await_count == 2  # the private bets' DMs
    betting_env.bot.nhl.landing.assert_not_awaited()
    kinds = [c.args[0] for c in betting_env.bot.journal.write.call_args_list]
    assert kinds.count("parlay_settled") == 3 and kinds[-1] == "debug_settle_example"
    logged = betting_env.bot.journal.write.call_args.kwargs
    assert (logged["away_score"], logged["home_score"], logged["props"]) == (2, 3, "all")
    assert "settled the example games (EXAMPLE 2 @ DEBUG 3, player" in logged["line"]
    # graded once: nothing is left open
    assert await settle_example(betting_env, 0, 0, "none") == debug.NOTHING_OPEN


SAMPLE, MOCK = example.EXAMPLE_GAMES[1:]
SAMPLE_ML = Selection(MONEYLINE, "DEMO")
MOCK_ML = Selection(MONEYLINE, "DRILL")


async def test_settle_example_settles_every_example_game_by_default(betting_env):
    db = betting_env.bot.db
    parlay = await place(
        db,
        example_leg(HOME_ML),
        example_leg(SAMPLE_ML, game=SAMPLE),
        example_leg(MOCK_ML, game=MOCK),
    )
    reply = await settle_example(betting_env, 1, 4, "all")
    assert reply == (
        "Final: EXAMPLE 1 @ DEBUG 4, SAMPLE 1 @ DEMO 4, MOCK 1 @ DRILL 4. "
        f"3 legs graded (3 won) on bets #{parlay.id}."
    )
    won = await parlays_store.get(db, parlay.id)
    assert won and won.status == WON and won.payout == 80
    logged = betting_env.bot.journal.write.call_args.kwargs
    assert logged["game_ids"] == [g.game_id for g in example.EXAMPLE_GAMES]


async def test_settle_example_settles_only_the_game_picked(betting_env):
    db = betting_env.bot.db
    first = await place(db, example_leg(HOME_ML))
    sample = await place(db, example_leg(SAMPLE_ML, game=SAMPLE))
    reply = await settle_example(betting_env, 4, 1, "all", str(SAMPLE.game_id))
    assert reply == f"Final: SAMPLE 4 @ DEMO 1. 1 legs graded (1 lost) on bets #{sample.id}."
    still = await parlays_store.get(db, first.id)
    assert still and still.status == OPEN
    assert [c.value for c in debug.GAME_CHOICES] == [
        debug.ALL_GAMES,
        *(str(g.game_id) for g in example.EXAMPLE_GAMES),
    ]
    assert [c.name for c in debug.GAME_CHOICES[1:]] == [
        "EXAMPLE @ DEBUG",
        "SAMPLE @ DEMO",
        "MOCK @ DRILL",
    ]


async def test_settle_example_with_no_prop_hitting(betting_env):
    db = betting_env.bot.db
    placed = await place(db, example_leg(HOME_ML), example_leg(ASHBY_SCORES, 3000))
    reply = await settle_example(betting_env, 4, 1, "none")
    assert "2 legs graded (2 lost)" in reply
    lost = await parlays_store.get(db, placed.id)
    assert lost and (lost.status, lost.payout) == (LOST, 0)


def test_random_props_hit_each_at_random():
    rng = MagicMock(spec=random.Random)
    rng.random.side_effect = [0.2, 0.7]
    legs = [
        PlacedLeg(1, 1, example_leg(ASHBY_SCORES), None, None, None),
        PlacedLeg(2, 1, example_leg(ASHBY_SCORES), None, None, None),
        PlacedLeg(3, 1, example_leg(HOME_ML), None, None, None),
    ]
    found = debug.example_verdicts(FIRST, legs, 1, 0, "random", NOW, timedelta(hours=48), rng)
    assert [grade for _, (grade, _) in found] == [WON, LOST, LOST]
    assert rng.random.call_count == 2  # one draw per player bet
