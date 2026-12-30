"""cogs.role_select: the #role-select message and its reaction roles (vezina-fse)."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import FakeChannel, FakeMessage, member, role, stale_cache
from vezina import names
from vezina.cogs import role_select as cog_mod
from vezina.config import Config
from vezina.exile import store as exile_store
from vezina.onboarding import store as profiles
from vezina.roles.role_select import INTRO, KV_KEY, TITLE
from vezina.services import pick_limit

CFG = Config()
CHANNEL_ID, MESSAGE_ID, SWEAR_JAR_ID = 600, 6001, 50
SWEAR = "🤬"
MONEY = "💰"  # Gambling


def permissionless(r) -> Any:
    r.permissions = discord.Permissions.none()
    return r


def fake_guild(*channels, members=()):
    channels = list(channels)
    return SimpleNamespace(
        id=1,
        roles=[permissionless(role(CFG.roles.swear_jar)), permissionless(role("Other"))],
        text_channels=channels,
        get_channel=lambda cid: next((c for c in channels if c.id == cid), None),
        get_member=lambda uid: next((m for m in members if m.id == uid), None),
    )


def swear_jar_role(guild):
    return next(r for r in guild.roles if r.name == CFG.roles.swear_jar)


def role_select_channel(messages=()):
    return FakeChannel(names.ROLE_SELECT, CHANNEL_ID, messages=messages, first_id=7000)


def bot_with(db, guild=None) -> Any:
    return SimpleNamespace(db=db, config=CFG, get_guild=lambda gid: guild, get_cog=lambda n: None)


def reaction(emoji, *users) -> Any:
    """A message reaction: `users()` lists who reacted, as discord.Reaction does."""

    async def listed():
        for user in users:
            yield user

    return SimpleNamespace(emoji=emoji, users=listed)


# --- /setup step ----------------------------------------------------------------


def test_registered_as_a_setup_step():
    assert (11, cog_mod.ensure_role_select_message) in cog_mod.RoleSelect.setup_steps


async def test_ensure_posts_the_message_and_stores_its_ref(db):
    channel = role_select_channel()
    swear_jar = FakeChannel(names.SWEAR_JAR, SWEAR_JAR_ID)
    books, tickers = FakeChannel(names.THE_BOOKS, 701), FakeChannel(names.TICKERS, 702)
    guild = fake_guild(channel, swear_jar, books, tickers)
    bot = bot_with(db, guild)
    assert await cog_mod.ensure_role_select_message(bot, guild) == "Role select message posted"
    assert await db.kv_get(KV_KEY) == f"{CHANNEL_ID}:7000"
    message = channel.messages[7000]
    embed = message.embeds[0]
    assert embed.title == TITLE
    assert embed.description == (
        f"{INTRO}\n\n🤬 **Swear Jar**: see <#{SWEAR_JAR_ID}>, the live feed of who swore\n"
        "💰 **Gambling**: see <#701> and <#702>"
    )
    assert message.add_reaction.await_args_list == [((SWEAR,),), ((MONEY,),)]

    # second run: nothing reposted, edited or re-reacted
    message.reactions = [
        reaction(emoji, member(1, bot=True)) for emoji in (SWEAR, MONEY)
    ]  # the bot's own
    assert await cog_mod.ensure_role_select_message(bot, guild) is None
    assert len(channel.sent) == 1
    message.edit.assert_not_awaited()
    assert message.add_reaction.await_count == 2


async def test_ensure_repairs_text_and_reactions(db):
    stale = FakeMessage(MESSAGE_ID, embed=discord.Embed(title=TITLE, description="old"))
    stale.reactions = [SimpleNamespace(emoji="🏒")]
    channel = role_select_channel([stale])
    guild = fake_guild(channel)
    await db.kv_set(KV_KEY, f"{CHANNEL_ID}:{MESSAGE_ID}")
    assert await cog_mod.ensure_role_select_message(bot_with(db, guild), guild) is None
    assert channel.sent == []
    # no #swear-jar: the name stays plain text
    assert "see #swear-jar, the live feed" in stale.embeds[0].description
    stale.clear_reaction.assert_awaited_once_with("🏒")
    assert stale.add_reaction.await_args_list == [((SWEAR,),), ((MONEY,),)]


async def test_ensure_takes_back_reactions_without_their_role(db):
    """A role reset by exile or /debug wipe-user leaves the 🤬 behind: /setup
    removes it (holders' and bots' reactions stay), and the remove events
    change no role."""
    stale = FakeMessage(MESSAGE_ID, embed=discord.Embed(title=TITLE, description="old"))
    reset, holder, bot_user = member(7), member(8), member(1, bot=True)
    gone = SimpleNamespace(id=9, bot=False)  # left the server
    stale.reactions = [reaction(SWEAR, bot_user, reset, holder, gone), reaction(MONEY, bot_user)]
    channel = role_select_channel([stale])
    guild = fake_guild(channel, members=[reset, holder, bot_user])
    holder.roles = [swear_jar_role(guild)]
    await db.kv_set(KV_KEY, f"{CHANNEL_ID}:{MESSAGE_ID}")
    bot = bot_with(db, guild)
    cog = cog_mod.RoleSelect(bot)
    bot.get_cog = lambda name: cog if name == cog_mod.COG_NAME else None
    assert await cog_mod.ensure_role_select_message(bot, guild) is None
    assert stale.remove_reaction.await_args_list == [((SWEAR, reset),), ((SWEAR, gone),)]
    stale.add_reaction.assert_not_awaited()

    # a moderator gives the reset member the role back before the event arrives
    reset.roles = [swear_jar_role(guild)]
    await cog.on_raw_reaction_remove(payload(user_id=7))
    reset.remove_roles.assert_not_awaited()
    assert cog.taken_back == {(9, SWEAR): None}  # its member left: no event handled


async def test_ensure_keeps_a_reaction_it_could_not_remove_unremembered(db, caplog):
    stale = FakeMessage(MESSAGE_ID, embed=discord.Embed(title=TITLE, description="old"))
    stale.remove_reaction.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    reset = member(7)
    stale.reactions = [reaction(SWEAR, reset)]
    channel = role_select_channel([stale])
    guild = fake_guild(channel, members=[reset])
    await db.kv_set(KV_KEY, f"{CHANNEL_ID}:{MESSAGE_ID}")
    bot = bot_with(db, guild)
    cog = cog_mod.RoleSelect(bot)
    bot.get_cog = lambda name: cog
    await cog_mod.ensure_role_select_message(bot, guild)
    assert "could not remove reaction" in caplog.text
    assert cog.taken_back == {}


async def test_ensure_reposts_a_deleted_message(db):
    channel = role_select_channel()
    guild = fake_guild(channel)
    await db.kv_set(KV_KEY, f"{CHANNEL_ID}:{MESSAGE_ID}")  # gone from the channel
    assert await cog_mod.ensure_role_select_message(bot_with(db, guild), guild) == (
        "Role select message posted"
    )
    assert await db.kv_get(KV_KEY) == f"{CHANNEL_ID}:7000"


async def test_ensure_skips_an_archived_namesake(db):
    archived = FakeChannel(names.ROLE_SELECT, 599, SimpleNamespace(name=names.ARCHIVE))
    channel = role_select_channel()
    guild = fake_guild(archived, channel)
    await cog_mod.ensure_role_select_message(bot_with(db, guild), guild)
    assert archived.sent == [] and len(channel.sent) == 1


async def test_ensure_without_the_channel(db):
    guild = fake_guild()
    result = await cog_mod.ensure_role_select_message(bot_with(db, guild), guild)
    assert result == f"Role select skipped: #{names.ROLE_SELECT} not found"


# --- reactions --------------------------------------------------------------------


@pytest.fixture
async def env(db):
    message = FakeMessage(MESSAGE_ID)
    channel = role_select_channel([message])
    m = member(7)
    guild = fake_guild(channel, members=[m])
    await db.kv_set(KV_KEY, f"{CHANNEL_ID}:{MESSAGE_ID}")
    await profiles.complete_onboarding(db, m.id)
    journal = SimpleNamespace(write=MagicMock())
    bot = bot_with(db, guild)
    bot.journal = journal
    cog = cog_mod.RoleSelect(bot)
    return SimpleNamespace(cog=cog, db=db, guild=guild, member=m, message=message, journal=journal)


def payload(emoji: Any = SWEAR, user_id=7, message_id=MESSAGE_ID, member=None) -> Any:
    return SimpleNamespace(
        guild_id=1,
        channel_id=CHANNEL_ID,
        message_id=message_id,
        user_id=user_id,
        member=member,
        emoji=discord.PartialEmoji(name=emoji) if isinstance(emoji, str) else emoji,
    )


async def test_reacting_gives_the_role_and_unreacting_takes_it_off(env):
    swear_jar = swear_jar_role(env.guild)
    await env.cog.on_raw_reaction_add(payload())
    env.member.add_roles.assert_awaited_once_with(swear_jar, reason=cog_mod.REASON)
    assert env.member.roles == [swear_jar]
    env.message.remove_reaction.assert_not_awaited()
    await env.cog.on_raw_reaction_remove(payload())
    env.member.remove_roles.assert_awaited_once_with(swear_jar, reason=cog_mod.REASON)
    assert env.member.roles == []


async def test_holders_keep_the_role_without_reacting(env):
    """Members who joined the swear jar before #role-select: reacting
    changes nothing they hold, and the role stays until they unreact."""
    swear_jar = swear_jar_role(env.guild)
    env.member.roles = [swear_jar]
    stale_cache(env.member)
    await env.cog.on_raw_reaction_add(payload())
    assert env.member.discord_roles == [swear_jar]
    env.message.remove_reaction.assert_not_awaited()


async def test_removing_a_reaction_never_added_is_harmless(env):
    """E.g. the bot taking back a refused reaction: the member lacks the role,
    and a removal of a role not held changes nothing on Discord."""
    stale_cache(env.member)
    await env.cog.on_raw_reaction_remove(payload())
    assert env.member.discord_roles == []
    await env.cog.on_raw_reaction_remove(payload("🏒"))
    env.member.remove_roles.assert_awaited_once()  # only the 🤬 one


async def test_unreacting_right_after_a_pick_takes_the_role_off(env):
    """The cache doesn't show the role just added yet: the unreact still takes it off."""
    stale_cache(env.member)
    await env.cog.on_raw_reaction_add(payload())
    await env.cog.on_raw_reaction_remove(payload())
    assert env.member.discord_roles == []


async def test_stray_reactions_are_taken_back(env):
    await env.cog.on_raw_reaction_add(payload("🏒"))
    custom = discord.PartialEmoji(name=SWEAR, id=123)  # a custom emoji, not the Unicode one
    await env.cog.on_raw_reaction_add(payload(custom))
    assert env.message.remove_reaction.await_args_list == [
        ((discord.PartialEmoji(name="🏒"), env.member),),
        ((custom, env.member),),
    ]
    env.member.add_roles.assert_not_awaited()


async def test_bots_and_other_messages_are_ignored(env):
    bot_member = member(99, bot=True)
    await env.cog.on_raw_reaction_add(payload(user_id=99, member=bot_member))
    await env.cog.on_raw_reaction_add(payload(message_id=12345))
    await env.cog.on_raw_reaction_add(SimpleNamespace(**{**vars(payload()), "guild_id": None}))
    bot_member.add_roles.assert_not_awaited()
    env.member.add_roles.assert_not_awaited()
    env.message.remove_reaction.assert_not_awaited()


async def test_nothing_happens_before_the_message_is_posted(env):
    env.cog.bot.db = SimpleNamespace(kv_get=AsyncMock(return_value=None))
    await env.cog.on_raw_reaction_add(payload())
    env.member.add_roles.assert_not_awaited()


async def test_a_pick_needs_finished_onboarding(env):
    newcomer = member(8)
    env.guild.get_member = lambda uid: newcomer if uid == 8 else None
    await env.cog.on_raw_reaction_add(payload(user_id=8))
    newcomer.add_roles.assert_not_awaited()
    env.message.remove_reaction.assert_awaited_once_with(discord.PartialEmoji(name=SWEAR), newcomer)


async def test_an_exiled_member_gets_no_role(env):
    await exile_store.add(env.db, 7, "", None)
    await env.cog.on_raw_reaction_add(payload())
    env.member.add_roles.assert_not_awaited()
    env.message.remove_reaction.assert_awaited_once_with(
        discord.PartialEmoji(name=SWEAR), env.member
    )


async def test_a_missing_role_takes_the_reaction_back(env, caplog):
    env.guild.roles = [r for r in env.guild.roles if r.name != CFG.roles.swear_jar]
    await env.cog.on_raw_reaction_add(payload())
    env.member.add_roles.assert_not_awaited()
    env.message.remove_reaction.assert_awaited_once()
    assert "run /setup" in caplog.text


async def test_a_role_that_grants_permissions_is_never_handed_out_nor_taken_off(env, caplog):
    swear_jar = swear_jar_role(env.guild)
    swear_jar.permissions = discord.Permissions(mention_everyone=True)
    await env.cog.on_raw_reaction_add(payload())
    env.member.add_roles.assert_not_awaited()
    env.message.remove_reaction.assert_awaited_once_with(
        discord.PartialEmoji(name=SWEAR), env.member
    )
    kind = env.journal.write.call_args.args[0]
    assert kind == "opt_in_role_refused"
    assert env.journal.write.call_args.kwargs["flags"] == ["mention_everyone"]
    assert "not giving opt-in role" in caplog.text
    # the bot taking that reaction back (or a holder unreacting) leaves the role alone
    env.member.roles = [swear_jar]
    await env.cog.on_raw_reaction_remove(payload())
    env.member.remove_roles.assert_not_awaited()
    assert env.member.roles == [swear_jar]
    swear_jar.permissions = discord.Permissions(attach_files=True)  # harmless, still refused
    await env.cog.on_raw_reaction_add(payload())
    env.member.add_roles.assert_not_awaited()


async def test_role_change_failures_are_logged_not_raised(env, caplog):
    env.member.add_roles = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    env.member.remove_roles = AsyncMock(side_effect=discord.HTTPException(MagicMock(), "down"))
    await env.cog.on_raw_reaction_add(payload())
    await env.cog.on_raw_reaction_remove(payload())
    assert "could not give opt-in role 'Swear Jar' for 7" in caplog.text
    assert "could not take off opt-in role 'Swear Jar' for 7" in caplog.text


async def test_a_failed_take_back_is_logged_not_raised(env, caplog):
    env.message.remove_reaction.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    await env.cog.on_raw_reaction_add(payload("🏒"))
    assert "could not remove reaction" in caplog.text
    assert env.cog.taken_back == {}  # the reaction stays: its later removal is the member's


async def test_a_taken_back_reaction_never_strips_a_held_role(env, monkeypatch):
    """A moderator gave the role to a member past the pick limit: the bot takes
    back their 🤬, and that remove event leaves the role; their own unreact later
    still takes it off."""
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: 0.0)
    for _ in range(cog_mod.PICK_LIMIT):
        assert not env.cog.picks.too_fast(env.member.id)
    swear_jar = swear_jar_role(env.guild)
    env.member.roles = [swear_jar]
    await env.cog.on_raw_reaction_add(payload())
    env.message.remove_reaction.assert_awaited_once()
    await env.cog.on_raw_reaction_remove(payload())  # the take-back's event
    env.member.remove_roles.assert_not_awaited()
    assert env.member.roles == [swear_jar]
    assert env.cog.taken_back == {}
    await env.cog.on_raw_reaction_remove(payload())
    env.member.remove_roles.assert_awaited_once_with(swear_jar, reason=cog_mod.REASON)


async def test_a_new_reaction_forgets_a_take_back_whose_event_was_missed(env):
    env.cog.remember_take_back(env.member.id, SWEAR)
    await env.cog.on_raw_reaction_add(payload())
    assert env.cog.taken_back == {}
    await env.cog.on_raw_reaction_remove(payload())
    env.member.remove_roles.assert_awaited_once()


def test_take_backs_remembered_are_capped_oldest_first(monkeypatch):
    monkeypatch.setattr(cog_mod, "TAKEN_BACK_CAP", 2)
    cog = cog_mod.RoleSelect(cast(Any, SimpleNamespace()))
    for uid in (1, 2, 3):
        cog.remember_take_back(uid, SWEAR)
    assert list(cog.taken_back) == [(2, SWEAR), (3, SWEAR)]
    assert cog.forget_take_back(3, discord.PartialEmoji(name=SWEAR))
    assert not cog.forget_take_back(3, SWEAR)


async def test_picks_past_the_limit_are_taken_back(env, monkeypatch):
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: 0.0)
    for _ in range(cog_mod.PICK_LIMIT):
        await env.cog.on_raw_reaction_add(payload())
    assert env.member.add_roles.await_count == cog_mod.PICK_LIMIT
    env.message.remove_reaction.assert_not_awaited()
    await env.cog.on_raw_reaction_add(payload())
    assert env.member.add_roles.await_count == cog_mod.PICK_LIMIT
    env.message.remove_reaction.assert_awaited_once()


def test_role_picks_have_their_own_budget():
    from vezina.cogs import roles as roles_cog

    bot = cast(Any, SimpleNamespace())
    assert cog_mod.RoleSelect(bot).picks is not roles_cog.Roles(bot).picks


async def test_reactions_from_one_member_are_handled_one_at_a_time():
    cog = cog_mod.RoleSelect(cast(Any, SimpleNamespace()))
    running, peak = 0, 0

    async def slow(payload, added):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    cog._handle_reaction = slow
    one = SimpleNamespace(user_id=1)
    await asyncio.gather(cog.handle_reaction(one, True), cog.handle_reaction(one, False))
    assert peak == 1
    assert len(cog.locks) == 0
