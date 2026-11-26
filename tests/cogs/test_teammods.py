from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import discord
import pytest

from vezina.cogs import teammods as cog_mod
from vezina.config import Config, TeamModsConfig
from vezina.nhl.teams import BY_ABBREV
from vezina.roles.selector import set_user_team
from vezina.teammods import store

TOR = "Toronto Maple Leafs"
GENERAL_ID = 300


def role(name):
    return SimpleNamespace(name=name, id=hash(name))


TEAM_MOD_ROLE = role("Team Moderator")


LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


def member(uid, *roles, bot=False, manage_guild=False):
    m = SimpleNamespace(
        id=uid,
        bot=bot,
        roles=[role(r) for r in roles],
        mention=f"<@{uid}>",
        guild_permissions=SimpleNamespace(manage_guild=manage_guild),
        created_at=LONG_AGO,
        joined_at=LONG_AGO,
        add_roles=None,
        remove_roles=None,
    )
    m.add_roles = AsyncMock(side_effect=lambda r, reason: m.roles.append(r))
    m.remove_roles = AsyncMock(side_effect=lambda r, reason: m.roles.remove(r))
    return m


async def established(db, uid, team="TOR"):
    """An onboarded fan who picked `team` long ago."""
    from vezina.onboarding import store as profiles

    await profiles.complete_onboarding(db, uid)
    await db.execute(
        "UPDATE user_profile SET team = ?, team_since = ? WHERE user_id = ?",
        (team, LONG_AGO.isoformat(), uid),
    )


class FakeTarget:
    """A category or channel that stores member permission overwrites."""

    def __init__(self, name, channels=()):
        self.name = name
        self.channels = list(channels)
        self.overwrites = {}

    def overwrites_for(self, obj):
        return self.overwrites.get(obj.id, discord.PermissionOverwrite())

    async def set_permissions(self, obj, overwrite, reason):
        if overwrite is None:
            self.overwrites.pop(obj.id, None)
        else:
            self.overwrites[obj.id] = overwrite


class FakeReaction:
    def __init__(self, emoji, users):
        self.emoji = emoji
        self._users = users

    async def users(self):
        for u in self._users:
            yield u


class FakeChannel:
    def __init__(self):
        self.id = GENERAL_ID
        self.name = "maple-leafs-general"
        self.mention = "#maple-leafs-general"
        self.messages = {}
        self.sent = []
        self.guild: Any = None

    async def send(self, content=None, embed=None, view=None):
        msg = SimpleNamespace(id=900 + len(self.sent), embed=embed, view=view, reactions=[])
        msg.edit = AsyncMock()
        self.messages[msg.id] = msg
        self.sent.append(content)
        return msg

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise discord.NotFound(MagicMock(status=404), "gone")
        return self.messages[message_id]


@pytest.fixture
async def env(db):
    general = FakeChannel()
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
    return SimpleNamespace(
        user=user,
        guild=env.guild,
        response=SimpleNamespace(send_message=AsyncMock()),
    )


async def nomination(db, nomination_id) -> store.Nomination:
    nom = await store.get_nomination(db, nomination_id)
    assert nom is not None
    return nom


def reply_text(inter):
    return inter.response.send_message.await_args.args[0]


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
    await env.cog.nominate.callback(env.cog, inter, env.members[nominee])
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
        await env.cog.veto.callback(env.cog, inter, 1)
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
    await env.cog.veto.callback(env.cog, inter, 1)
    assert "No open nomination" in reply_text(inter)
    assert (await nomination(env.db, 1)).status == "passed"


async def test_veto(env):
    await nominate(env)
    denied = interaction(env, env.members[1])
    await env.cog.veto.callback(env.cog, denied, 1)
    assert "Only server moderators" in reply_text(denied)
    inter = interaction(env, env.members[5])
    await env.cog.veto.callback(env.cog, inter, 1)
    assert (await nomination(env.db, 1)).status == "vetoed"
    assert "vetoed" in env.general.sent[-1]
    await env.cog.veto.callback(env.cog, inter, 1)
    assert "No open nomination" in reply_text(inter)


async def test_remove_clears_row_and_overwrites(env):
    target = env.members[2]
    await store.add_team_mod(env.db, 2, "TOR")
    await cog_mod.set_mod_overwrites(env.guild, BY_ABBREV["TOR"], target, grant=True)
    inter = interaction(env, env.members[5])
    await env.cog.remove.callback(env.cog, inter, target, "tor")
    assert "Removed" in reply_text(inter)
    assert not await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites == {}
    assert all(c.overwrites == {} for c in env.category.channels)
    await env.cog.remove.callback(env.cog, inter, target, "TOR")
    assert "is not a" in reply_text(inter)
    await env.cog.remove.callback(env.cog, inter, target, "XXX")
    assert "Unknown team" in reply_text(inter)


async def test_remove_keeps_other_overwrite_flags(env):
    target = env.members[2]
    env.category.overwrites[2] = discord.PermissionOverwrite(view_channel=True)
    team = BY_ABBREV["TOR"]
    await cog_mod.set_mod_overwrites(env.guild, team, target, grant=True)
    await cog_mod.set_mod_overwrites(env.guild, team, target, grant=False)
    assert env.category.overwrites[2] == discord.PermissionOverwrite(view_channel=True)


async def test_list(env):
    await store.add_team_mod(env.db, 2, "TOR")
    await store.add_team_mod(env.db, 3, "EDM")
    inter = interaction(env, env.members[5])
    await env.cog.list_mods.callback(env.cog, inter, None)
    assert reply_text(inter) == "Edmonton Oilers: <@3>\nToronto Maple Leafs: <@2>"
    await env.cog.list_mods.callback(env.cog, inter, "TOR")
    assert reply_text(inter) == "Toronto Maple Leafs: <@2>"
    await env.cog.list_mods.callback(env.cog, inter, "VGK")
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
    await env.cog.remove.callback(env.cog, inter, SimpleNamespace(id=77), "TOR")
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

    await profiles.set_minor(env.db, 2, True)
    assert "can't be a team moderator" in reply_text(await nominate(env))
    await profiles.set_minor(env.db, 2, False)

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


async def test_on_ready_revokes_departed_mods(env):
    await store.add_team_mod(env.db, 77, "TOR")
    await store.add_team_mod(env.db, 2, "TOR")
    env.guild.chunked = True
    env.bot.get_guild = lambda gid: env.guild
    await env.cog.on_ready()
    assert not await store.is_team_mod(env.db, 77, "TOR")
    assert await store.is_team_mod(env.db, 2, "TOR")


def vote_interaction(env, uid) -> Any:
    return SimpleNamespace(
        user=env.members[uid], response=SimpleNamespace(send_message=AsyncMock())
    )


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
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), None)
    assert "Appointed" in reply_text(inter)
    assert await store.is_team_mod(env.db, 2, "TOR")
    assert env.category.overwrites[2].manage_messages
    assert "appointed a Toronto Maple Leafs moderator" in env.general.sent[-1]
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), "TOR")
    assert "already" in reply_text(inter)


async def test_appoint_closes_their_open_nomination(env):
    await nominate(env)
    await store.cast_vote(env.db, 1, 10, True)
    inter = interaction(env, env.members[5])
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), "TOR")
    nom = await nomination(env.db, 1)
    assert nom.status == "appointed"
    assert await store.votes(env.db, 1) == (set(), set())
    env.general.messages[nom.message_id].edit.assert_awaited_with(view=None)
    assert "Nomination #1 is closed" in env.general.sent[-1]


async def test_appoint_refusals(env):
    inter = interaction(env, env.members[1])
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), "TOR")
    assert "Only server moderators" in reply_text(inter)
    inter = interaction(env, env.members[5])
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), "XXX")
    assert "Unknown team" in reply_text(inter)
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 3), "TOR")
    assert "must hold the Toronto Maple Leafs role" in reply_text(inter)
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 4), "TOR")
    assert "Bots" in reply_text(inter)
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 5), None)
    assert "no team role" in reply_text(inter)
    await env.db.execute("UPDATE user_profile SET is_minor = 1 WHERE user_id = 2")
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), "TOR")
    assert "can't be a team moderator" in reply_text(inter)
    assert not await store.is_team_mod(env.db, 2, "TOR")


def has_badge(m):
    return TEAM_MOD_ROLE in m.roles


async def test_team_mod_role_follows_election_and_removal(env):
    nom = await open_poll(env, yes=[1, 10, 11])
    assert await cog_mod.close_nomination(env.bot, nom) == "passed"
    assert has_badge(env.members[2])
    inter = interaction(env, env.members[5])
    await env.cog.remove.callback(env.cog, inter, env.members[2], "TOR")
    assert not has_badge(env.members[2])


async def test_team_mod_role_on_appoint(env):
    inter = interaction(env, env.members[5])
    await env.cog.appoint.callback(env.cog, inter, appoint_target(env, 2), "TOR")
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
        del TEAM_MOD_ROLE.members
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
