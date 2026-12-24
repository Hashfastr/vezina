import dataclasses
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import discord
import pytest

from tests.fakes import (
    LONG_AGO,
    FakeChannel,
    FakeTarget,
    fake_interaction,
    invoke_checked,
    member,
    role,
)
from vezina.cogs import teammods as cog_mod
from vezina.config import Config, TeamModsConfig
from vezina.nhl.teams import BY_ABBREV
from vezina.roles.selector import set_user_team
from vezina.teammods import store

TOR = "Toronto Maple Leafs"
GENERAL_ID = 300


TEAM_MOD_ROLE = role("Team Moderator")


async def established(db, uid, team="TOR"):
    """An onboarded fan who picked `team` long ago."""
    from vezina.onboarding import store as profiles

    await profiles.complete_onboarding(db, uid)
    await db.execute(
        "UPDATE user_profile SET team = ?, team_since = ? WHERE user_id = ?",
        (team, LONG_AGO.isoformat(), uid),
    )


class FakeReaction:
    def __init__(self, emoji, users):
        self.emoji = emoji
        self._users = users

    async def users(self):
        for u in self._users:
            yield u


@pytest.fixture
async def env(db):
    general = FakeChannel("maple-leafs-general", GENERAL_ID, first_id=900)
    category = FakeTarget(TOR, [FakeTarget("maple-leafs-general"), FakeTarget("maple-leafs-feed")])
    members = {
        1: member(1, TOR),
        2: member(2, TOR),
        3: member(3, "Edmonton Oilers"),
        4: member(4, TOR, bot=True),
        5: member(5, "Moderator"),
    }
    for uid in range(10, 16):
        members[uid] = member(uid, TOR)
    for uid, m in members.items():
        if not m.bot:
            await established(db, uid, "EDM" if uid == 3 else "TOR")
    guild = SimpleNamespace(
        text_channels=[general],
        categories=[category],
        get_member=members.get,
        roles=[TEAM_MOD_ROLE],
    )
    general.guild = guild
    config = Config(teammods=TeamModsConfig(min_turnout=3))
    bot: Any = SimpleNamespace(
        db=db, config=config, get_channel=lambda cid: general if cid == GENERAL_ID else None
    )
    return SimpleNamespace(
        cog=cog_mod.TeamMods(bot),
        bot=bot,
        db=db,
        guild=guild,
        general=general,
        category=category,
        members=members,
    )


def interaction(env, user):
    return fake_interaction(user=user, guild=env.guild, client=env.bot)


async def invoke(command, cog, inter, *args):
    """Run a command as Discord would on a fresh interaction: checks first."""
    inter.response.reset()
    await invoke_checked(command, cog, inter, *args)


async def nomination(db, nomination_id) -> store.Nomination:
    nom = await store.get_nomination(db, nomination_id)
    assert nom is not None
    return nom


def reply_text(inter):
    text, kwargs = inter.sent[-1]
    assert kwargs.get("ephemeral") is True
    return text


def test_registered_setup_step():
    assert (40, cog_mod.restore_overwrites_step) in cog_mod.TeamMods.setup_steps


async def test_member_team_prefers_stored_pick(db):
    both = member(1, "Edmonton Oilers", TOR)
    team = await cog_mod.member_team(db, both)
    assert team is not None and team.abbrev == "TOR"  # first in TEAMS order
    await set_user_team(db, 1, "EDM")
    team = await cog_mod.member_team(db, both)
    assert team is not None and team.abbrev == "EDM"
    assert await cog_mod.member_team(db, member(2)) is None


async def nominate(env, nominator=1, nominee=2):
    inter = interaction(env, env.members[nominator])
    await invoke(env.cog.nominate, env.cog, inter, env.members[nominee])
    return inter


async def test_nominate_posts_poll(env):
    inter = await nominate(env)
    assert "Nomination #1 posted" in reply_text(inter)
    nom = await nomination(env.db, 1)
    assert (nom.team, nom.nominee_id, nom.nominator_id, nom.status) == ("TOR", 2, 1, "open")
    msg = env.general.messages[nom.message_id]
    assert nom.channel_id == GENERAL_ID and nom.vote_buttons
    assert msg.embed.footer.text == "Nomination #1"
    ids = [item.custom_id for item in msg.view.children]
    assert ids == ["teammod:vote:yes:1", "teammod:vote:no:1"]  # buttons, not reactions
    closes = datetime.fromisoformat(nom.closes_at)
    assert timedelta(hours=24) <= closes - datetime.now(UTC) <= timedelta(hours=48)
    assert closes.astimezone(ZoneInfo("America/New_York")).time() == time()  # ET midnight


async def test_nominate_rejections(env):
    assert "team role" in reply_text(await nominate(env, nominator=5, nominee=2))
    assert "fan" in reply_text(await nominate(env, nominator=1, nominee=3))
    await store.add_team_mod(env.db, 2, "TOR")
    assert "already" in reply_text(await nominate(env))
    await store.remove_team_mod(env.db, 2, "TOR")
    await nominate(env)
    assert "open nomination" in reply_text(await nominate(env, nominator=10))
    assert len(env.general.messages) == 1


async def open_poll(env, yes=(), no=()):
    """A button poll with these votes stored (as cast_vote records them)."""
    await nominate(env)
    for uid in yes:
        await store.cast_vote(env.db, 1, uid, True)
    for uid in no:
        await store.cast_vote(env.db, 1, uid, False)
    return await nomination(env.db, 1)


async def open_reaction_poll(env, yes=(), no=()):
    """A legacy poll (opened before button votes) counted from ✅/❌ reactions."""
    await nominate(env)
    await env.db.execute("UPDATE nominations SET vote_buttons = 0")
    nom = await nomination(env.db, 1)
    msg = env.general.messages[nom.message_id]
    users = env.members
    msg.reactions = [
        FakeReaction("✅", [users[u] for u in yes]),
        FakeReaction("❌", [users[u] for u in no]),
    ]
    return nom


async def test_close_counts_only_eligible_voters(env):
    # 3 = other team, 4 = bot, 2 = nominee, 99 = left the server: none count
    nom = await open_poll(env, yes=[2, 3, 4, 10, 11, 99], no=[12])
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert "(✅ 2 / ❌ 1)" in env.general.sent[-1]
    assert await store.votes(env.db, 1) == (set(), set())  # forgotten once decided
    env.general.messages[nom.message_id].edit.assert_awaited_once_with(view=None)


async def test_legacy_reaction_poll_still_counts(env):
    nom = await open_reaction_poll(env, yes=[2, 3, 10, 11], no=[12])
    msg = env.general.messages[nom.message_id]
    msg.reactions[0]._users.append(SimpleNamespace(id=99))
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert "(✅ 2 / ❌ 1)" in env.general.sent[-1]


async def test_close_pass_grants_overwrites(env):
    nom = await open_poll(env, yes=[1, 10, 11], no=[12])
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert await store.is_team_mod(env.db, 2, "TOR")
    assert (await nomination(env.db, 1)).status == "passed"
    for target in [env.category, *env.category.channels]:
        ow = target.overwrites[2]
        assert ow.manage_messages and ow.manage_threads
    assert "now a Toronto Maple Leafs moderator" in env.general.sent[-1]


async def test_close_pass_announced_when_overwrites_fail(env):
    nom = await open_poll(env, yes=[1, 10, 11], no=[12])
    env.category.set_permissions = AsyncMock(side_effect=discord.Forbidden(MagicMock(), "no"))
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert await store.is_team_mod(env.db, 2, "TOR")
    assert "now a Toronto Maple Leafs moderator" in env.general.sent[-1]
    assert "a server moderator will finish it" in env.general.sent[-1]


async def test_close_fails_on_tie_or_low_turnout(env):
    nom = await open_poll(env, yes=[1, 10], no=[11, 12])
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites == {}
    assert "approvals must outnumber rejections" in env.general.sent[-1]


async def test_close_explains_uncounted_votes(env):
    nom = await open_poll(env, yes=[1, 2, 3])  # 2 is the nominee, 3 an Oilers fan
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"
    text = env.general.sent[-1]
    assert "1 eligible vote(s), at least 3 needed" in text
    assert "2 vote(s) not counted" in text


async def test_close_fails_when_nominee_left_team(env):
    nom = await open_poll(env, yes=[1, 10, 11])
    env.members[2].roles = []
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"


async def test_close_deleted_legacy_message_fails(env):
    nom = await open_reaction_poll(env)
    env.general.messages.clear()
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"
    assert "deleted" in env.general.sent[-1]


async def test_close_polls_loop_closes_only_due(env, db):
    await open_poll(env, yes=[1, 10, 11])
    await db.execute("UPDATE nominations SET closes_at = ?", ("2000-01-01T00:00:00+00:00",))
    await nominate(env, nominator=14, nominee=13)  # second, not yet due
    await env.cog.close_polls.coro(env.cog)
    assert (await nomination(db, 1)).status == "passed"
    assert (await nomination(db, 2)).status == "open"


async def test_veto_during_close_wins(env, monkeypatch):
    nom = await open_poll(env, yes=[1, 10, 11], no=[12])
    counting = cog_mod.eligible_voters

    async def vetoed_while_counting(*args):
        """A server-mod veto lands while the closing poll is still counting votes."""
        inter = interaction(env, env.members[5])
        await invoke(env.cog.veto, env.cog, inter, 1)
        return await counting(*args)

    monkeypatch.setattr(cog_mod, "eligible_voters", vetoed_while_counting)
    assert await cog_mod.close_nomination(env.bot, nom) == "vetoed"
    assert (await nomination(env.db, 1)).status == "vetoed"
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites == {}
    assert "vetoed" in env.general.sent[-1]


async def test_veto_after_close_is_refused(env):
    nom = await open_poll(env, yes=[1, 10, 11], no=[12])
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    inter = interaction(env, env.members[5])
    await invoke(env.cog.veto, env.cog, inter, 1)
    assert "No open nomination" in reply_text(inter)
    assert (await nomination(env.db, 1)).status == "passed"


async def test_veto(env):
    await nominate(env)
    denied = interaction(env, env.members[1])
    await invoke(env.cog.veto, env.cog, denied, 1)
    assert "Only server moderators" in reply_text(denied)
    inter = interaction(env, env.members[5])
    await invoke(env.cog.veto, env.cog, inter, 1)
    nom = await nomination(env.db, 1)
    assert nom.status == "vetoed"
    assert "vetoed" in env.general.sent[-1]
    env.general.messages[nom.message_id].edit.assert_awaited_once_with(view=None)
    await invoke(env.cog.veto, env.cog, inter, 1)
    assert "No open nomination" in reply_text(inter)


async def test_remove_clears_row_and_overwrites(env):
    target = env.members[2]
    await store.add_team_mod(env.db, 2, "TOR")
    await cog_mod.set_mod_overwrites(env.guild, BY_ABBREV["TOR"], target, grant=True)
    inter = interaction(env, env.members[5])
    await invoke(env.cog.remove, env.cog, inter, target, "tor")
    assert "Removed" in reply_text(inter)
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites == {}
    assert all(c.overwrites == {} for c in env.category.channels)
    await invoke(env.cog.remove, env.cog, inter, target, "TOR")
    assert "is not a" in reply_text(inter)
    await invoke(env.cog.remove, env.cog, inter, target, "XXX")
    assert "Unknown team" in reply_text(inter)


async def test_remove_keeps_other_overwrite_flags(env):
    """A mute and a view deny stay; a view allow goes (it beats the Exiled deny)."""
    target = env.members[2]
    general, feed = env.category.channels
    env.category.overwrites[2] = discord.PermissionOverwrite(send_messages=False)
    general.overwrites[2] = discord.PermissionOverwrite(view_channel=False)
    feed.overwrites[2] = discord.PermissionOverwrite(view_channel=True, send_messages=False)
    team = BY_ABBREV["TOR"]
    await cog_mod.set_mod_overwrites(env.guild, team, target, grant=True)
    await cog_mod.set_mod_overwrites(env.guild, team, target, grant=False)
    assert env.category.overwrites[2] == discord.PermissionOverwrite(send_messages=False)
    assert general.overwrites[2] == discord.PermissionOverwrite(view_channel=False)
    assert feed.overwrites[2] == discord.PermissionOverwrite(send_messages=False)


async def test_list(env):
    await store.add_team_mod(env.db, 2, "TOR")
    await store.add_team_mod(env.db, 3, "EDM")
    inter = interaction(env, env.members[5])
    await invoke(env.cog.list_mods, env.cog, inter, None)
    assert reply_text(inter) == "Edmonton Oilers: <@3>\nToronto Maple Leafs: <@2>"
    await invoke(env.cog.list_mods, env.cog, inter, "TOR")
    assert reply_text(inter) == "Toronto Maple Leafs: <@2>"
    await invoke(env.cog.list_mods, env.cog, inter, "VGK")
    assert reply_text(inter) == "No team moderators."


async def test_restore_step(env):
    await store.add_team_mod(env.db, 2, "TOR")
    await store.add_team_mod(env.db, 77, "TOR")  # not in guild: skipped
    assert await cog_mod.restore_overwrites_step(env.bot, env.guild) == (
        "Team moderator permissions restored: 1"
    )
    assert env.category.overwrites[2].manage_messages


async def test_restore_step_skips_overwrites_in_place(env, monkeypatch):
    await store.add_team_mod(env.db, 2, "TOR")
    await cog_mod.restore_overwrites_step(env.bot, env.guild)
    calls = AsyncMock()
    for target in [env.category, *env.category.channels]:
        monkeypatch.setattr(target, "set_permissions", calls)
    assert await cog_mod.restore_overwrites_step(env.bot, env.guild) == (
        "Team moderator permissions restored: 1"
    )
    calls.assert_not_awaited()


async def test_switching_team_revokes_team_mod(env):
    team = BY_ABBREV["TOR"]
    mod = env.members[2]
    await store.add_team_mod(env.db, 2, "TOR")
    await cog_mod.set_mod_overwrites(env.guild, team, mod, grant=True)
    before = SimpleNamespace(id=2, roles=[SimpleNamespace(name=TOR, id=1)])
    after = SimpleNamespace(
        id=2, roles=[SimpleNamespace(name="Edmonton Oilers", id=2)], guild=env.guild
    )
    await env.cog.on_member_update(before, after)
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites == {}


async def test_unrelated_role_change_keeps_team_mod(env):
    await store.add_team_mod(env.db, 2, "TOR")
    roles = [SimpleNamespace(name=TOR, id=1)]
    after = SimpleNamespace(id=2, roles=[*roles, SimpleNamespace(name="x", id=9)], guild=env.guild)
    await env.cog.on_member_update(SimpleNamespace(id=2, roles=roles), after)
    assert await store.is_team_mod(env.db, 2, "TOR")


async def test_leaving_revokes_team_mod(env):
    await store.add_team_mod(env.db, 2, "TOR")
    await env.cog.on_member_remove(SimpleNamespace(id=2, guild=env.guild))
    assert not await store.is_team_mod(env.db, 2, "TOR")


async def test_remove_departed_mod_by_user(env):
    await store.add_team_mod(env.db, 77, "TOR")
    inter = interaction(env, env.members[5])
    await invoke(env.cog.remove, env.cog, inter, SimpleNamespace(id=77), "TOR")
    assert "Removed" in reply_text(inter)
    assert not await store.is_team_mod(env.db, 77, "TOR")


async def test_restore_step_revokes_mods_off_their_team(env):
    await store.add_team_mod(env.db, 3, "TOR")  # member 3 holds Edmonton, not Toronto
    summary = await cog_mod.restore_overwrites_step(env.bot, env.guild)
    assert summary is not None and "revoked (left their team): 1" in summary
    assert not await store.is_team_mod(env.db, 3, "TOR")


async def test_alts_and_team_hoppers_do_not_count(env):
    from datetime import UTC, datetime

    fresh = datetime.now(UTC) - timedelta(days=1)
    env.members[10].created_at = fresh  # alt account
    env.members[11].joined_at = fresh  # joined yesterday
    nom = await open_poll(env, yes=[1, 10, 11, 12, 13], no=[14])
    await env.db.execute(  # 12 switched to TOR after the poll opened
        "UPDATE user_profile SET team_since = ? WHERE user_id = 12",
        ((datetime.now(UTC) + timedelta(minutes=1)).isoformat(),),
    )
    await cog_mod.close_nomination(env.bot, nom)
    assert "(✅ 2 / ❌ 1)" in env.general.sent[-1]  # only 1 and 13


async def test_nomination_guards(env):
    from vezina.onboarding import store as profiles

    env.members[1].created_at = datetime.now(UTC)
    assert "account" in reply_text(await nominate(env))
    env.members[1].created_at = cog_mod.datetime(2020, 1, 1, tzinfo=UTC)

    assert await profiles.claim_minor(env.db, 2, True)
    assert "can't be a team moderator" in reply_text(await nominate(env))
    # an age answer can't be re-claimed: correct it directly
    await env.db.execute("UPDATE user_profile SET is_minor = 0 WHERE user_id = 2")

    await nominate(env)
    assert "still open" in reply_text(await nominate(env, nominator=1, nominee=13))


class FakeDiscordTarget:
    """Like a real channel: overwrites keyed by target objects, edit(overwrites=)."""

    def __init__(self, name, channels=(), overwrites=None):
        self.name, self.channels = name, list(channels)
        self.ows = dict(overwrites or {})
        self.edit = AsyncMock(side_effect=self._edit)

    @property
    def overwrites(self):
        return {discord.Object(uid): ow for uid, ow in self.ows.items()}

    def overwrites_for(self, obj):
        return self.ows.get(obj.id, discord.PermissionOverwrite())

    async def set_permissions(self, obj, overwrite, reason):
        raise AssertionError("set_permissions rejects a discord.Object")

    async def _edit(self, overwrites, reason):
        self.ows = {k.id: v for k, v in overwrites.items()}


async def test_restore_step_revokes_mods_who_left_while_offline(env):
    mod_flags = discord.PermissionOverwrite(manage_messages=True, manage_threads=True)
    feed = FakeDiscordTarget(
        "maple-leafs-feed",
        overwrites={77: discord.PermissionOverwrite(manage_messages=True, send_messages=True)},
    )
    category = FakeDiscordTarget(TOR, [feed], overwrites={77: mod_flags, 99: mod_flags})
    guild = SimpleNamespace(categories=[category], chunked=True, get_member=lambda uid: None)
    await store.add_team_mod(env.db, 77, "TOR")
    assert await cog_mod.restore_overwrites_step(env.bot, guild) == (
        "Team moderators revoked (left the server): 1"
    )
    assert not await store.is_team_mod(env.db, 77, "TOR")
    assert set(category.ows) == {99}  # someone else's overwrite untouched
    assert feed.ows[77] == discord.PermissionOverwrite(send_messages=True)  # other flags kept
    # rewritten as a member overwrite: discord.Object without type=Role
    gone = next(k for k in feed.edit.await_args_list[-1].kwargs["overwrites"] if k.id == 77)
    assert gone.type is not discord.Role


async def test_departed_mods_kept_until_member_list_complete(env):
    await store.add_team_mod(env.db, 77, "TOR")
    guild = SimpleNamespace(categories=[], chunked=False, get_member=lambda uid: None)
    assert await cog_mod.revoke_departed_mods(env.bot, guild) == 0
    assert await store.is_team_mod(env.db, 77, "TOR")


@pytest.mark.parametrize("guild_id", [0, 1234])  # 0: no [bot] guild_id, the joined guild
async def test_on_ready_revokes_departed_mods(env, guild_id):
    await store.add_team_mod(env.db, 77, "TOR")
    await store.add_team_mod(env.db, 2, "TOR")
    env.guild.chunked = True
    env.bot.config = dataclasses.replace(
        env.bot.config, bot=dataclasses.replace(env.bot.config.bot, guild_id=guild_id)
    )
    env.bot.guilds = [env.guild]
    env.bot.get_guild = lambda gid: env.guild if gid == 1234 else None
    await env.cog.on_ready()
    assert not await store.is_team_mod(env.db, 77, "TOR")
    assert await store.is_team_mod(env.db, 2, "TOR")


def vote_interaction(env, uid) -> Any:
    return interaction(env, env.members[uid])


async def vote(env, uid, approve=True, nomination_id=1):
    inter = vote_interaction(env, uid)
    await cog_mod.handle_vote(env.bot, inter, nomination_id, approve)
    return reply_text(inter)


async def test_button_votes_are_stored_and_changeable(env):
    await nominate(env)
    assert "Vote recorded" in await vote(env, 10)
    assert "Vote recorded" in await vote(env, 11)
    assert "reject" in await vote(env, 11, approve=False)
    assert await store.votes(env.db, 1) == ({10}, {11})


async def test_ineligible_button_votes_are_refused(env):
    await nominate(env)
    assert "own nomination" in await vote(env, 2)
    assert "Toronto Maple Leafs fans" in await vote(env, 3)
    assert "Bots" in await vote(env, 4)
    env.members[12].created_at = datetime.now(UTC)  # alt account
    assert "account" in await vote(env, 12)
    assert await store.votes(env.db, 1) == (set(), set())
    assert "closed" in await vote(env, 10, nomination_id=99)


async def test_votes_survive_a_team_mod_deleting_the_poll(env):
    """Team mods hold manage_messages: deleting the poll (or its reactions) must not
    change the outcome. Votes live in the DB and the poll is reposted."""
    nom = await open_poll(env, yes=[1, 10, 11], no=[12])
    old_id = nom.message_id
    del env.general.messages[old_id]
    await env.cog.on_raw_message_delete(SimpleNamespace(message_id=old_id))
    nom = await nomination(env.db, 1)
    assert nom.message_id != old_id and nom.message_id in env.general.messages
    assert "deleted" in env.general.sent[-1]
    reposted = env.general.messages[nom.message_id]
    assert reposted.view.children[0].custom_id == "teammod:vote:yes:1"
    env.general.messages.clear()  # even a purge of the repost doesn't lose the votes
    await env.cog.on_raw_bulk_message_delete(SimpleNamespace(message_ids={nom.message_id}))
    nom = await nomination(env.db, 1)
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert "(✅ 3 / ❌ 1)" in env.general.sent[-1]


async def test_deleting_unrelated_messages_reposts_nothing(env):
    await nominate(env)
    sent = len(env.general.sent)
    await env.cog.on_raw_message_delete(SimpleNamespace(message_id=12345))
    assert len(env.general.sent) == sent


async def test_vote_button_custom_id_round_trip():
    import re

    button = cog_mod.VoteButton(False, 7)
    match = re.fullmatch(cog_mod.VoteButton.__discord_ui_compiled_template__, button.custom_id)
    assert match is not None
    no_interaction: Any = None  # from_custom_id doesn't use it
    parsed = await cog_mod.VoteButton.from_custom_id(no_interaction, button.item, match)
    assert (parsed.approve, parsed.nomination_id) == (False, 7)


def appoint_target(env, uid):
    m = env.members[uid]
    m.mention = f"<@{uid}>"
    return m


async def test_appoint_grants_without_a_vote(env):
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), None)
    assert "Appointed" in reply_text(inter)
    assert await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites[2].manage_messages
    assert "appointed a Toronto Maple Leafs moderator" in env.general.sent[-1]
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert "already" in reply_text(inter)


async def test_polls_and_appointments_skip_an_archived_namesake(env):
    """A parked #maple-leafs-general (Archive, or Legacy after /cutover) never
    gets the poll or the appointment note: the live one does."""
    parked = FakeChannel("maple-leafs-general", 899, SimpleNamespace(name="Legacy"))
    env.guild.text_channels.insert(0, parked)
    await nominate(env)
    assert (await nomination(env.db, 1)).channel_id == GENERAL_ID
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), "TOR")
    assert "appointed a Toronto Maple Leafs moderator" in env.general.sent[-1]
    assert parked.sent == []


async def test_appoint_closes_their_open_nomination(env):
    await nominate(env)
    await store.cast_vote(env.db, 1, 10, True)
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    nom = await nomination(env.db, 1)
    assert nom.status == "appointed"
    assert await store.votes(env.db, 1) == (set(), set())
    env.general.messages[nom.message_id].edit.assert_awaited_with(view=None)
    assert "Nomination #1 is closed" in env.general.sent[-1]


async def test_appoint_refusals(env):
    inter = interaction(env, env.members[1])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert "Only server moderators" in reply_text(inter)
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "XXX")
    assert "Unknown team" in reply_text(inter)
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 4), "TOR")
    assert "Bots" in reply_text(inter)
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 5), None)
    assert "no team role" in reply_text(inter)
    await env.db.execute("UPDATE user_profile SET is_minor = 1 WHERE user_id = 2")
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert "can't be a team moderator" in reply_text(inter)
    assert not await store.is_team_mod(env.db, 2, "TOR")


def has_badge(m):
    return TEAM_MOD_ROLE in m.roles


async def test_team_mod_role_follows_election_and_removal(env):
    nom = await open_poll(env, yes=[1, 10, 11])
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert has_badge(env.members[2])
    inter = interaction(env, env.members[5])
    await invoke(env.cog.remove, env.cog, inter, env.members[2], "TOR")
    assert not has_badge(env.members[2])


async def test_team_mod_role_on_appoint(env):
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert has_badge(env.members[2])
    env.members[2].add_roles.assert_awaited_once()


async def test_team_mod_role_kept_while_moderating_another_team(env):
    m = env.members[2]
    await store.add_team_mod(env.db, 2, "EDM")  # e.g. a second team
    await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    await cog_mod.revoke_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    assert has_badge(m)


async def test_switching_team_drops_team_mod_role(env):
    m = env.members[2]
    await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    before = SimpleNamespace(roles=list(m.roles))
    m.roles = [r for r in m.roles if r.name != TOR]
    m.guild = env.guild
    await env.cog.on_member_update(before, m)
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert not has_badge(m)


async def test_restore_step_syncs_team_mod_role(env):
    await store.add_team_mod(env.db, 2, "TOR")  # elected, badge missing
    stray = env.members[10]
    stray.roles.append(TEAM_MOD_ROLE)  # badge without moderating
    TEAM_MOD_ROLE.members = [stray]
    try:
        await cog_mod.restore_overwrites_step(env.bot, env.guild)
    finally:
        TEAM_MOD_ROLE.members = []
    assert has_badge(env.members[2]) and not has_badge(stray)


async def test_departed_member_role_not_touched(env):
    m = env.members[2]
    await store.add_team_mod(env.db, 2, "TOR")
    del env.members[2]  # gone from the guild
    await env.cog.on_member_remove(
        SimpleNamespace(id=2, guild=env.guild, roles=[], add_roles=m.add_roles)
    )
    m.add_roles.assert_not_awaited()
    assert not await store.is_any_team_mod(env.db, 2)


async def test_nominate_whose_poll_cannot_be_posted_does_not_block_the_nominee(env):
    env.general.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    inter = await nominate(env)
    assert "Couldn't post the poll" in reply_text(inter)
    assert (await nomination(env.db, 1)).status == "failed"
    assert not await store.has_open_nomination(env.db, 2)
    assert await store.open_nominations_by(env.db, 1) == 0


async def test_votes_after_the_announced_close_are_refused(env):
    await nominate(env)
    assert "Vote recorded" in await vote(env, 10)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await env.db.execute("UPDATE nominations SET closes_at = ?", (past,))  # loop not run yet
    assert "closed" in await vote(env, 11)
    assert "closed" in await vote(env, 10, approve=False)
    assert await store.votes(env.db, 1) == ({10}, set())


async def test_cog_unload_unregisters_vote_buttons(env):
    env.bot.add_dynamic_items = MagicMock()
    env.bot.remove_dynamic_items = MagicMock()
    env.bot.wait_until_ready = AsyncMock()
    await env.cog.cog_load()
    await env.cog.cog_unload()
    env.bot.add_dynamic_items.assert_called_once_with(cog_mod.VoteButton)
    env.bot.remove_dynamic_items.assert_called_once_with(cog_mod.VoteButton)


@pytest.mark.parametrize(
    "custom_id",
    ["teammod:vote:maybe:1", "teammod:vote:yes:", "teammod:vote:yes:1:2", "mod:vote:yes:1"],
)
def test_malformed_vote_button_ids_do_not_match(custom_id):
    assert cog_mod.VoteButton.__discord_ui_compiled_template__.fullmatch(custom_id) is None


async def test_appoint_and_remove_defer_before_discord_work(env):
    """Granting/revoking edits roles and every category channel: past Discord's
    3 s answer window, so the command defers first and follows up privately."""
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert inter.response.deferred == [{"ephemeral": True}]
    assert "Appointed" in reply_text(inter)
    await invoke(env.cog.remove, env.cog, inter, env.members[2], "TOR")
    assert inter.response.deferred == [{"ephemeral": True}]
    assert "Removed" in reply_text(inter)


async def test_cheap_refusals_answer_without_deferring(env):
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "XXX")
    await invoke(env.cog.remove, env.cog, inter, env.members[2], "XXX")
    assert inter.response.deferred == []
    assert "Unknown team" in reply_text(inter)


@pytest.mark.parametrize("name", ["veto", "appoint", "remove", "list_mods"])
def test_teammod_commands_are_moderator_only(env, name):
    assert getattr(env.cog, name).checks  # permissions.moderator_only


async def test_exiled_mod_loses_every_team_and_overwrite(env):
    """Exile is absolute: rows, role and the team-mod flags of member overwrites
    go, also an overwrite left behind with no row (an earlier clear failed)."""
    m = env.members[2]
    await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    await store.add_team_mod(env.db, 2, "EDM")
    feed = env.category.channels[1]
    feed.overwrites[2] = discord.PermissionOverwrite(manage_messages=True, send_messages=False)
    category = FakeDiscordTarget(
        TOR, overwrites={77: discord.PermissionOverwrite(manage_threads=True)}
    )
    assert await cog_mod.revoke_exiled(env.bot, env.guild, 2) == 2
    assert not await store.is_any_team_mod(env.db, 2)
    assert not has_badge(m)
    assert env.category.overwrites == {} and env.category.channels[0].overwrites == {}
    assert feed.overwrites[2] == discord.PermissionOverwrite(send_messages=False)  # a mute stays
    leftover = SimpleNamespace(categories=[category], get_member=lambda uid: None)
    assert await cog_mod.revoke_exiled(env.bot, leftover, 77) == 0  # no row, not a member
    assert category.ows == {}


async def test_restore_step_revokes_exiled_mods_instead_of_restoring(env):
    from vezina.exile import store as exile_store

    await store.add_team_mod(env.db, 2, "TOR")  # still holds the team role
    await store.add_team_mod(env.db, 10, "TOR")
    await exile_store.add(env.db, 2, "", None)
    summary = await cog_mod.restore_overwrites_step(env.bot, env.guild)
    assert summary == (
        "Team moderator permissions restored: 1\nTeam moderators revoked (exiled): 1"
    )
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert 2 not in env.category.overwrites and env.category.overwrites[10].manage_messages


async def test_exiled_members_are_never_made_team_mods(env):
    from vezina.exile import store as exile_store

    await exile_store.add(env.db, 2, "", None)
    assert not await cog_mod.grant_team_mod(env.bot, env.guild, env.members[2], BY_ABBREV["TOR"])
    assert not await store.is_any_team_mod(env.db, 2) and env.category.overwrites == {}
    assert "can't be a team moderator" in reply_text(await nominate(env))
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert "exiled" in reply_text(inter)
    assert not await store.is_any_team_mod(env.db, 2)


async def test_exiled_nominee_fails_the_close(env):
    from vezina.exile import store as exile_store

    nom = await open_poll(env, yes=[1, 10, 11])
    await exile_store.add(env.db, 2, "", None)
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"
    assert not await store.is_any_team_mod(env.db, 2) and env.category.overwrites == {}
    assert "exile" not in env.general.sent[-1]  # announced like a nominee who left the team


async def change_roles(env, m, *role_names):
    """`m` now holds exactly `role_names` (and their badge); fires on_member_update."""
    before = SimpleNamespace(roles=list(m.roles))
    m.roles = [role(n) for n in role_names] + [r for r in m.roles if r == TEAM_MOD_ROLE]
    m.guild = env.guild
    await env.cog.on_member_update(before, m)


async def test_appoint_for_a_team_whose_role_they_lack_is_cross_team(env):
    """Team roles are one per member: server mods appoint an Edmonton fan for
    Toronto without the role; the row is not fan-bound."""
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), "TOR")
    assert reply_text(inter).endswith(
        "as a Toronto Maple Leafs moderator. Cross-team: kept when they change team role."
    )
    assert await store.get_team_mod(env.db, 3, "TOR") == store.TeamMod("TOR", 3, False)
    assert env.category.overwrites[3].manage_messages and has_badge(env.members[3])
    assert env.category.overwrites[3].view_channel  # the category shows only to the team role
    assert "<@3> was appointed a Toronto Maple Leafs moderator" in env.general.sent[-1]
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), "TOR")
    assert "already a Toronto Maple Leafs moderator" in reply_text(inter)


async def test_appoint_refuses_a_member_not_onboarded(env):
    """A cross-team grant's member view allow would beat the Unverified role's deny."""
    await env.db.execute("UPDATE user_profile SET onboarded_at = NULL WHERE user_id = 3")
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), "TOR")
    assert "must finish onboarding first" in reply_text(inter)
    assert not await store.is_team_mod(env.db, 3, "TOR")


async def test_appoint_for_their_own_team_stays_fan_bound(env):
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert "Cross-team" not in reply_text(inter)
    assert await store.get_team_mod(env.db, 2, "TOR") == store.TeamMod("TOR", 2, True)
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), None)
    assert await store.get_team_mod(env.db, 3, "EDM") == store.TeamMod("EDM", 3, True)


async def test_one_member_moderates_several_teams(env):
    """A fan-bound Edmonton mod also appointed for Toronto: switching away from
    Edmonton drops only Edmonton; Toronto (cross-team) and the badge stay."""
    m = env.members[3]
    assert await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["EDM"])
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), "TOR")
    inter = interaction(env, env.members[5])
    await invoke(env.cog.list_mods, env.cog, inter, None)
    assert reply_text(inter) == "Edmonton Oilers: <@3>\nToronto Maple Leafs: <@3> (cross-team)"
    await change_roles(env, m, "Vegas Golden Knights")
    assert await store.all_team_mods(env.db) == [store.TeamMod("TOR", 3, False)]
    assert env.category.overwrites[3].manage_messages and has_badge(m)


async def test_cross_team_mod_keeps_the_team_after_picking_and_dropping_it(env):
    """A cross-team row for the team they later pick as fans stays cross-team:
    the server mods' appointment doesn't hinge on the fan role."""
    m = env.members[3]
    assert await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"], fan_bound=False)
    await change_roles(env, m, TOR)
    await change_roles(env, m, "Edmonton Oilers")
    assert await store.get_team_mod(env.db, 3, "TOR") == store.TeamMod("TOR", 3, False)
    assert env.category.overwrites[3].manage_messages


async def test_restore_step_restores_cross_team_mods(env):
    await store.add_team_mod(env.db, 3, "TOR", fan_bound=False)  # holds Edmonton
    assert await cog_mod.restore_overwrites_step(env.bot, env.guild) == (
        "Team moderator permissions restored: 1"
    )
    assert await store.is_team_mod(env.db, 3, "TOR")
    assert env.category.overwrites[3].manage_messages and has_badge(env.members[3])


async def test_cross_team_mods_still_revoked_on_leave_exile_and_remove(env):
    from vezina.exile import store as exile_store

    for uid in (1, 2, 3):
        await store.add_team_mod(env.db, uid, "TOR", fan_bound=False)
    await env.cog.on_member_remove(SimpleNamespace(id=1, guild=env.guild))
    assert not await store.is_team_mod(env.db, 1, "TOR")
    await exile_store.add(env.db, 2, "", None)
    assert await cog_mod.revoke_exiled(env.bot, env.guild, 2) == 1
    inter = interaction(env, env.members[5])
    await invoke(env.cog.remove, env.cog, inter, env.members[3], "TOR")
    assert "Removed" in reply_text(inter)
    assert await store.all_team_mods(env.db) == []


def tor_targets(env):
    return [env.category, *env.category.channels]


async def test_cross_team_mod_may_view_the_team_category(env):
    """The team category shows only to the team role: a cross-team mod gets a
    view_channel allow there, and no send flag (the read-only feed stays so).
    A fan-bound mod sees it through the role and gets no view allow."""
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 3), "TOR")
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    for target in tor_targets(env):
        assert target.overwrites[3] == discord.PermissionOverwrite(
            view_channel=True, manage_messages=True, manage_threads=True
        )
        assert target.overwrites[2].view_channel is None and target.overwrites[2].manage_messages


async def test_restore_step_gives_cross_team_mods_view(env):
    await store.add_team_mod(env.db, 3, "TOR", fan_bound=False)
    await store.add_team_mod(env.db, 2, "TOR")
    await cog_mod.restore_overwrites_step(env.bot, env.guild)
    assert all(t.overwrites[3].view_channel for t in tor_targets(env))
    assert not any(t.overwrites[2].view_channel for t in tor_targets(env))


async def test_cross_team_view_cleared_on_remove_exile_and_leave(env):
    """A leftover member view allow would beat the Exiled role's deny."""
    from vezina.exile import store as exile_store

    tor = BY_ABBREV["TOR"]
    for uid in (1, 2, 3):
        await cog_mod.grant_team_mod(env.bot, env.guild, env.members[uid], tor, fan_bound=False)
    assert all(t.overwrites[uid].view_channel for t in tor_targets(env) for uid in (1, 2, 3))
    env.members[1].guild = env.guild
    await env.cog.on_member_remove(env.members[1])
    await exile_store.add(env.db, 2, "", None)
    await cog_mod.revoke_exiled(env.bot, env.guild, 2)
    inter = interaction(env, env.members[5])
    await invoke(env.cog.remove, env.cog, inter, env.members[3], "TOR")
    assert all(t.overwrites == {} for t in tor_targets(env))


async def test_fan_bound_revoke_clears_a_leftover_view_allow(env):
    m = env.members[2]
    await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    env.category.overwrites[2].view_channel = True  # e.g. left by an earlier cross-team grant
    await change_roles(env, m, "Edmonton Oilers")
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert 2 not in env.category.overwrites


async def test_departed_or_exiled_users_view_allow_is_cleared_by_id(env):
    """clear_departed_overwrites also rewrites a channel holding only a view allow."""
    view = discord.PermissionOverwrite(view_channel=True)
    feed = FakeDiscordTarget("maple-leafs-feed", overwrites={77: view, 99: view})
    category = FakeDiscordTarget(TOR, [feed], overwrites={77: view})
    guild = SimpleNamespace(categories=[category], get_member=lambda uid: None)
    await cog_mod.revoke_exiled(env.bot, guild, 77)
    assert category.ows == {} and set(feed.ows) == {99}


async def test_grant_waits_for_a_concurrent_exile(env):
    """grant_team_mod checks the exile list under exile_lock: an /exile holding
    it (adding the row, then revoke_exiled) is seen once it lets go."""
    import asyncio

    from vezina.exile import store as exile_store
    from vezina.exile.locks import exile_lock

    lock = exile_lock(3)
    async with lock:
        grant = asyncio.create_task(
            cog_mod.grant_team_mod(
                env.bot, env.guild, env.members[3], BY_ABBREV["TOR"], fan_bound=False
            )
        )
        await asyncio.sleep(0)
        assert not grant.done()
        await exile_store.add(env.db, 3, "", None)
    assert not await grant
    assert not await store.is_any_team_mod(env.db, 3)
    assert all(t.overwrites == {} for t in tor_targets(env))


async def test_appoint_of_a_member_exiled_meanwhile_grants_nothing(env, monkeypatch):
    """grant_team_mod refuses (False) a member exiled after appoint's own check:
    no success reply, announcement or closed nomination (vezina-d9z)."""
    await nominate(env)
    monkeypatch.setattr(cog_mod, "grant_team_mod", AsyncMock(return_value=False))
    sent = len(env.general.sent)
    inter = interaction(env, env.members[5])
    await invoke(env.cog.appoint, env.cog, inter, appoint_target(env, 2), "TOR")
    assert "exiled" in reply_text(inter)
    assert len(env.general.sent) == sent
    assert (await nomination(env.db, 1)).status == store.OPEN


async def test_close_whose_grant_is_refused_fails_the_nomination(env, monkeypatch):
    """Exiled between the close's check and the grant: the claimed "passed" is
    turned into "failed" and announced like a nominee who left the team (vezina-d9z)."""
    nom = await open_poll(env, yes=[1, 10, 11])
    monkeypatch.setattr(cog_mod, "grant_team_mod", AsyncMock(return_value=False))
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"
    assert (await nomination(env.db, nom.id)).status == "failed"
    assert "failed" in env.general.sent[-1]
    assert "no longer a fan of the team" in env.general.sent[-1]


# --- vezina-9nf.38: minors found out after the nomination or the grant ---------


async def test_a_nominee_found_to_be_a_minor_during_the_poll_fails_the_close(env):
    from vezina.onboarding import store as profiles

    nom = await open_poll(env, yes=[1, 10, 11])
    await profiles.mark_minor(env.db, 2)  # a moderator added the minor role meanwhile
    assert await cog_mod.close_nomination(env.bot, nom) == "failed"
    assert not await store.is_any_team_mod(env.db, 2) and env.category.overwrites == {}
    text = env.general.sent[-1]
    assert "no longer a fan of the team" in text  # announced like one who left the team
    assert "minor" not in text.lower() and env.bot.config.roles.minor not in text


async def test_a_team_mod_given_the_minor_role_loses_every_team(env):
    m = env.members[2]
    await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    await store.add_team_mod(env.db, 2, "EDM", fan_bound=False)
    await change_roles(env, m, TOR, env.bot.config.roles.minor)
    assert not await store.is_any_team_mod(env.db, 2)
    assert env.category.overwrites == {} and not has_badge(m)


async def test_minor_team_mods_stay_where_minors_may_moderate(env):
    teammods = dataclasses.replace(env.bot.config.teammods, minors_can_moderate=True)
    env.bot.config = dataclasses.replace(env.bot.config, teammods=teammods)
    m = env.members[2]
    await cog_mod.grant_team_mod(env.bot, env.guild, m, BY_ABBREV["TOR"])
    await change_roles(env, m, TOR, env.bot.config.roles.minor)
    assert await store.is_team_mod(env.db, 2, "TOR")
    assert await cog_mod.restore_overwrites_step(env.bot, env.guild) == (
        "Team moderator permissions restored: 1"
    )


async def test_minor_team_mods_are_revoked_on_startup_and_by_setup(env):
    """The minor role was added while the bot was offline (cogs.onboarding
    remembers it in the profile): startup and /setup revoke them instead of
    restoring their permissions."""
    from vezina.onboarding import store as profiles

    await store.add_team_mod(env.db, 2, "TOR")
    await store.add_team_mod(env.db, 10, "TOR")
    env.members[10].roles.append(role(env.bot.config.roles.minor))
    env.bot.guilds = [env.guild]
    env.guild.chunked = True
    await env.cog.on_ready()
    assert not await store.is_team_mod(env.db, 10, "TOR")
    assert await store.is_team_mod(env.db, 2, "TOR")
    await profiles.mark_minor(env.db, 2)
    assert await cog_mod.restore_overwrites_step(env.bot, env.guild) == (
        "Team moderators revoked (no longer eligible): 1"
    )
    assert not await store.is_any_team_mod(env.db, 2) and env.category.overwrites == {}
