from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest
from discord import app_commands

from vezina import names
from vezina.cogs import team_gifs as cog_mod
from vezina.config import Config
from vezina.teamgifs import rehost, rules, store
from vezina.teammods.store import add_team_mod

CFG = Config()
URL = "https://media.tenor.com/abc/goal.gif"
GIF_BYTES = b"GIF89a-reviewed"
BOT_ID = 1000
GOAL = app_commands.Choice(name="Goal", value="goal")
WIN = app_commands.Choice(name="Win", value="win")


async def proposal(db, proposal_id) -> store.Proposal:
    p = await store.get_proposal(db, proposal_id)
    assert p is not None
    return p


def member(uid, *roles, bot=False, manage_guild=False):
    return SimpleNamespace(
        id=uid,
        bot=bot,
        roles=[SimpleNamespace(name=r) for r in roles],
        mention=f"<@{uid}>",
        guild_permissions=SimpleNamespace(manage_guild=manage_guild),
    )


class FakeMessage:
    def __init__(self, id, embed):
        self.id = id
        self.embeds = [embed] if embed else []
        self.add_reaction = AsyncMock()
        self.remove_reaction = AsyncMock()
        self.delete = AsyncMock()
        self.file: Any = None
        self.file_bytes: bytes | None = None

    async def edit(self, embed=None, allowed_mentions=None):
        self.embeds = [embed]


class FakeChannel:
    def __init__(self, name, cid, category=None):
        self.name, self.id, self.category = name, cid, category
        self.messages = {}
        self.sent = []

    async def send(self, content=None, embed=None, file=None, allowed_mentions=None):
        assert allowed_mentions is not None
        assert allowed_mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        msg = FakeMessage(5000 + len(self.messages), embed)
        msg.file = file
        msg.file_bytes = file.fp.read() if file else None
        self.messages[msg.id] = msg
        self.sent.append(content)
        return msg

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(MagicMock(status=404), "gone")
        return self.messages[mid]

    def get_partial_message(self, mid):
        return self.messages[mid]


@pytest.fixture(autouse=True)
def fake_download(monkeypatch, tmp_path):
    """Proposals download the GIF; here the host serves `served` (changeable)."""
    calls = []
    state = SimpleNamespace(calls=calls, dir=tmp_path / "team_gifs", served=GIF_BYTES)

    async def fetch(http, url):
        calls.append(url)
        ext = rehost.media_extension(state.served)
        if ext is None:
            raise rehost.NotMedia("page, not a file")
        return state.served, ext

    monkeypatch.setattr(cog_mod.rehost, "fetch", fetch)
    monkeypatch.setattr(cog_mod.rehost, "GIF_DIR", state.dir)
    return state


def stored_files(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir() if p.is_file()) if d.is_dir() else []


def pending_files(d: Path) -> list[str]:
    return stored_files(d / "pending")


@pytest.fixture
def env(db):
    tor_cat = SimpleNamespace(name="Toronto Maple Leafs")
    approvals = FakeChannel(names.MOD_APPROVALS, 1)
    general = FakeChannel("maple-leafs-general", 2, tor_cat)
    elsewhere = FakeChannel("hockey-talk", 3, SimpleNamespace(name=names.COMMUNITY))
    channels = {c.id: c for c in (approvals, general, elsewhere)}
    members = {
        10: member(10),  # team mod (added in tests)
        11: member(11),  # plain fan
        12: member(12, CFG.roles.moderator),
        13: member(13, manage_guild=True),
        14: member(14, bot=True),
    }
    guild = SimpleNamespace(id=77, text_channels=list(channels.values()), get_member=members.get)
    bot = SimpleNamespace(
        db=db,
        config=CFG,
        user=SimpleNamespace(id=BOT_ID),
        get_guild=lambda gid: guild if gid == 77 else None,
        get_channel=channels.get,
    )
    cog = cog_mod.TeamGifs(cast(Any, bot))
    cog.http = MagicMock(spec=httpx.AsyncClient)  # unused: rehost.download is faked
    return SimpleNamespace(
        db=db,
        bot=bot,
        cog=cog,
        guild=guild,
        approvals=approvals,
        general=general,
        elsewhere=elsewhere,
        members=members,
    )


def interaction(env, uid, channel=None):
    send = AsyncMock()
    deferred = []

    async def defer(**kwargs):
        deferred.append(kwargs)

    return SimpleNamespace(
        user=env.members[uid],
        guild=env.guild,
        channel=channel or env.general,
        response=SimpleNamespace(send_message=send, defer=defer, is_done=lambda: bool(deferred)),
        followup=SimpleNamespace(send=send),  # same mock: reply_text reads either
    )


def reply_text(inter):
    assert inter.response.send_message.await_args.kwargs["ephemeral"] is True
    return inter.response.send_message.await_args.args[0]


async def propose(env, uid=10, event=GOAL, url=URL, channel=None):
    inter = interaction(env, uid, channel)
    await env.cog.set_gif.callback(env.cog, inter, event, url)
    return inter


def payload(env, uid, message_id, emoji="✅"):
    return SimpleNamespace(
        guild_id=77,
        channel_id=env.approvals.id,
        message_id=message_id,
        user_id=uid,
        member=None,
        emoji=emoji,
    )


@pytest.fixture
async def team_mod(env):
    await add_team_mod(env.db, 10, "TOR")


# --- /teamgif set ------------------------------------------------------------


async def test_set_posts_proposal(env, team_mod, fake_download):
    inter = await propose(env)
    assert "Proposal #1" in reply_text(inter)
    msg = env.approvals.messages[5000]
    embed = msg.embeds[0]
    assert embed.image.url == "attachment://proposal-1.gif"
    assert msg.file.filename == "proposal-1.gif"
    assert msg.file_bytes == GIF_BYTES  # moderators review the downloaded bytes
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Current"] == "goal.gif (built-in)"
    assert fields["Proposed"] == URL
    assert fields["Proposed by"] == "<@10>"
    assert "Toronto Maple Leafs" in embed.title and "Goal" in embed.title
    assert [c.args[0] for c in msg.add_reaction.await_args_list] == ["✅", "❌"]
    p = await store.proposal_for_message(env.db, 5000)
    assert p is not None
    assert (p.team, p.event, p.url, p.proposer_id, p.status) == ("TOR", "goal", URL, 10, "pending")
    assert pending_files(fake_download.dir) == ["1.gif"]


async def test_set_shows_current_approved_gif(env, team_mod):
    await store.set_team_gif(env.db, "TOR", "goal", "https://example.com/old.gif")
    await propose(env)
    fields = {f.name: f.value for f in env.approvals.messages[5000].embeds[0].fields}
    assert fields["Current"] == "https://example.com/old.gif"


async def test_set_outside_team_category(env, team_mod):
    inter = await propose(env, channel=env.elsewhere)
    assert "team's category" in reply_text(inter)
    assert env.approvals.messages == {}


async def test_set_requires_team_mod(env, team_mod):
    inter = await propose(env, uid=11)
    assert "Only Toronto Maple Leafs moderators" in reply_text(inter)
    assert env.approvals.messages == {}


async def test_set_team_mod_of_other_team_rejected(env):
    await add_team_mod(env.db, 10, "EDM")
    inter = await propose(env, uid=10)
    assert "Only" in reply_text(inter)


async def test_set_server_mod_allowed(env):
    await propose(env, uid=12)
    assert 5000 in env.approvals.messages


async def test_set_invalid_url(env, team_mod):
    inter = await propose(env, url="http://example.com/a.gif")
    assert reply_text(inter) == rules.NOT_HTTPS
    assert env.approvals.messages == {}


async def test_set_without_approvals_channel(env, team_mod):
    env.guild.text_channels.remove(env.approvals)
    inter = await propose(env)
    assert "aren't set up" in reply_text(inter)
    assert await store.get_proposal(env.db, 1) is None


async def test_set_send_failure_marks_failed(env, team_mod):
    env.approvals.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "x"))
    inter = await propose(env)
    assert "went wrong" in reply_text(inter)
    assert (await proposal(env.db, 1)).status == rules.FAILED


async def test_new_proposal_supersedes_pending(env, team_mod):
    await propose(env)
    await propose(env, event=WIN)  # other event, untouched
    await propose(env, url="https://example.com/new.gif")
    first, win, newest = [await proposal(env.db, i) for i in (1, 2, 3)]
    assert (first.status, win.status, newest.status) == ("superseded", "pending", "pending")
    stamped = env.approvals.messages[5000].embeds[0]
    assert {f.name: f.value for f in stamped.fields}["Superseded by"] == "Proposal #3"


async def test_supersede_tolerates_deleted_message(env, team_mod):
    await propose(env)
    del env.approvals.messages[5000]
    await propose(env)
    assert (await proposal(env.db, 1)).status == rules.SUPERSEDED


# --- Reactions ---------------------------------------------------------------


async def test_mod_approves(env, team_mod):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert (await proposal(env.db, 1)).status == rules.APPROVED
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert stored.endswith("TOR-goal-1.gif")  # our copy, not the link
    fields = {f.name: f.value for f in env.approvals.messages[5000].embeds[0].fields}
    assert fields["Approved by"] == "<@12>"
    assert "<@10>" in env.general.sent[-1] and "approved" in env.general.sent[-1]


async def test_manage_guild_denies(env, team_mod):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 13, 5000, "❌"))
    assert (await proposal(env.db, 1)).status == rules.DENIED
    assert await store.team_gifs(env.db, "TOR") == {}
    assert "denied" in env.general.sent[-1]


async def test_non_mod_reaction_removed(env, team_mod):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 10, 5000, "✅"))  # team mod is not a server mod
    msg = env.approvals.messages[5000]
    msg.remove_reaction.assert_awaited_once_with("✅", env.members[10])
    assert (await proposal(env.db, 1)).status == rules.PENDING


async def test_other_emoji_from_mod_removed(env, team_mod):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "👍"))
    env.approvals.messages[5000].remove_reaction.assert_awaited_once()
    assert (await proposal(env.db, 1)).status == rules.PENDING


async def test_bot_reactions_ignored(env, team_mod):
    await propose(env)
    await env.cog.handle_reaction(payload(env, BOT_ID, 5000, "✅"))
    await env.cog.handle_reaction(payload(env, 14, 5000, "✅"))
    env.approvals.messages[5000].remove_reaction.assert_not_awaited()
    assert (await proposal(env.db, 1)).status == rules.PENDING


async def test_unrelated_message_ignored(env, team_mod):
    await env.cog.handle_reaction(payload(env, 12, 4242, "✅"))
    assert env.general.sent == []


async def test_double_handling_ignored(env, team_mod):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    await env.cog.handle_reaction(payload(env, 13, 5000, "❌"))
    assert (await proposal(env.db, 1)).status == rules.APPROVED
    assert list(await store.team_gifs(env.db, "TOR")) == ["goal"]
    assert len(env.general.sent) == 1


async def test_superseded_proposal_ignores_reactions(env, team_mod):
    await propose(env)
    await propose(env, url="https://example.com/new.gif")
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert await store.team_gifs(env.db, "TOR") == {}


# --- /gifs and /teamgif reset -------------------------------------------------


async def test_show_all_and_one(env):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    inter = interaction(env, 11)
    await env.cog.show.callback(env.cog, inter, None)
    text = reply_text(inter)
    assert f"**Goal**: {URL}" in text and "**Win**: (default placeholder)" in text
    assert cog_mod.gif_status({}, "goal") == "(default: goal.gif (built-in))"
    inter = interaction(env, 11)
    await env.cog.show.callback(env.cog, inter, WIN)
    assert "Goal" not in reply_text(inter)


async def test_show_outside_team_category(env):
    inter = interaction(env, 11, env.elsewhere)
    await env.cog.show.callback(env.cog, inter, None)
    assert "team's category" in reply_text(inter)


async def test_reset(env):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    inter = interaction(env, 12)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert "reset to the default" in reply_text(inter)
    assert await store.team_gifs(env.db, "TOR") == {}
    inter = interaction(env, 12)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert "already uses the default" in reply_text(inter)


async def test_reset_needs_a_team_or_server_moderator(env):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    inter = interaction(env, 11)  # a plain fan
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert "Only Toronto Maple Leafs moderators" in reply_text(inter)
    assert await store.team_gifs(env.db, "TOR") == {"goal": URL}


async def test_team_mod_reset_waits_for_a_server_moderator(env, team_mod):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    inter = interaction(env, 10)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert "Reset request #1" in reply_text(inter)
    assert await store.team_gifs(env.db, "TOR") == {"goal": URL}  # not yet
    msg = env.approvals.messages[5000]
    assert msg.file is None and "GIF reset" in msg.embeds[0].title
    p = await proposal(env.db, 1)
    assert (p.kind, p.status, p.url) == (rules.RESET, rules.PENDING, "")
    await env.cog.handle_reaction(payload(env, 10, 5000, "✅"))  # a team mod can't approve
    assert await store.team_gifs(env.db, "TOR") == {"goal": URL}
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert await store.team_gifs(env.db, "TOR") == {}
    assert (await proposal(env.db, 1)).status == rules.APPROVED
    assert "reset request #1 was approved" in env.general.sent[-1]


async def test_denied_reset_keeps_the_gif(env, team_mod):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    await env.cog.reset.callback(env.cog, interaction(env, 10), GOAL)
    await env.cog.handle_reaction(payload(env, 13, 5000, "❌"))
    assert await store.team_gifs(env.db, "TOR") == {"goal": URL}
    assert (await proposal(env.db, 1)).status == rules.DENIED


async def test_team_mod_reset_of_a_default_gif_is_refused(env, team_mod):
    inter = interaction(env, 10)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert "already uses the default" in reply_text(inter)
    assert env.approvals.messages == {}


async def test_newer_proposal_supersedes_a_pending_reset(env, team_mod):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    await env.cog.reset.callback(env.cog, interaction(env, 10), GOAL)
    await propose(env)
    assert (await proposal(env.db, 1)).status == rules.SUPERSEDED


def test_teamgif_is_for_team_moderators_and_gifs_for_everyone():
    from vezina import permissions

    assert cog_mod.TeamGifs.group.default_permissions == permissions.TEAM_MODERATOR
    assert (
        cog_mod.TeamGifs.show.name == "gifs" and cog_mod.TeamGifs.show.default_permissions is None
    )


async def test_reset_outside_team_category(env):
    inter = interaction(env, 12, env.elsewhere)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert "team's category" in reply_text(inter)


def test_period_end_not_offered_for_gifs():
    from vezina.cogs import team_gifs

    assert [c.value for c in team_gifs.EVENT_CHOICES] == ["goal", "powerplay", "win"]


async def test_setup_copies_previously_approved_links(env, fake_download):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    await store.set_team_gif(env.db, "EDM", "win", str(fake_download.dir / "already.gif"))
    env.cog.http = object()
    env.bot.get_cog = lambda name: env.cog
    assert await cog_mod.rehost_step(env.bot, None) == "Team GIFs copied locally: 1"
    assert fake_download.calls == [URL]  # local files left alone
    assert (await store.team_gifs(env.db, "TOR"))["goal"].endswith("TOR-goal.gif")
    assert await cog_mod.rehost_step(env.bot, None) is None  # nothing left to copy


# --- Reviewed bytes, pending files, orphan cleanup ---------------------------

MP4 = b"\x00\x00\x00\x18ftypisom-video"


async def test_approval_stores_the_reviewed_bytes_not_a_new_download(env, team_mod, fake_download):
    """A host serving different bytes after the proposal can't change what is stored."""
    await propose(env)
    fake_download.served = b"GIF89a-swapped"
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert fake_download.calls == [URL]  # downloaded once, at proposal time
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert Path(stored).read_bytes() == GIF_BYTES == env.approvals.messages[5000].file_bytes
    assert stored_files(fake_download.dir) == ["TOR-goal-1.gif"]
    assert pending_files(fake_download.dir) == []


async def test_set_rejects_a_link_that_is_not_media(env, team_mod, fake_download):
    fake_download.served = b"<html>tenor page</html>"
    inter = await propose(env)
    assert reply_text(inter) == cog_mod.NOT_DOWNLOADABLE
    assert env.approvals.messages == {}
    assert await store.get_proposal(env.db, 1) is None


async def test_mp4_is_attached_without_embed_image(env, team_mod, fake_download):
    fake_download.served = MP4
    await propose(env)
    msg = env.approvals.messages[5000]
    assert msg.file.filename == "proposal-1.mp4" and msg.embeds[0].image.url is None
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert stored.endswith("TOR-goal-1.mp4") and Path(stored).read_bytes() == MP4


async def test_second_approval_keeps_the_stored_copy(env, team_mod, fake_download):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    await env.cog.handle_reaction(payload(env, 13, 5000, "✅"))
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert stored.endswith("TOR-goal-1.gif") and Path(stored).read_bytes() == GIF_BYTES
    assert stored_files(fake_download.dir) == ["TOR-goal-1.gif"]
    assert len(env.general.sent) == 1


async def test_racing_approval_leaves_the_stored_copy(env, team_mod, fake_download, monkeypatch):
    """Two ✅ handled concurrently both see the proposal pending; the loser must
    neither touch the stored copy nor report a missing file."""
    await propose(env)
    stale = await store.proposal_for_message(env.db, 5000)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    monkeypatch.setattr(cog_mod.store, "proposal_for_message", AsyncMock(return_value=stale))
    await env.cog.handle_reaction(payload(env, 13, 5000, "✅"))
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert Path(stored).read_bytes() == GIF_BYTES
    assert stored_files(fake_download.dir) == ["TOR-goal-1.gif"]
    assert env.approvals.sent[-1] is None  # no "can't be approved" notice
    env.approvals.messages[5000].remove_reaction.assert_not_awaited()
    assert len(env.general.sent) == 1


async def test_approval_without_pending_file_stays_pending(env, team_mod, fake_download):
    await propose(env)
    (fake_download.dir / "pending" / "1.gif").unlink()
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert (await proposal(env.db, 1)).status == rules.PENDING  # can still be denied
    assert await store.team_gifs(env.db, "TOR") == {}
    assert "can't be approved" in env.approvals.sent[-1]
    env.approvals.messages[5000].remove_reaction.assert_awaited_once()


async def test_denied_proposal_pending_file_deleted(env, team_mod, fake_download):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "❌"))
    assert pending_files(fake_download.dir) == []
    assert stored_files(fake_download.dir) == []


async def test_superseded_proposal_pending_file_deleted(env, team_mod, fake_download):
    await propose(env)
    await propose(env)
    assert pending_files(fake_download.dir) == ["2.gif"]


async def test_failed_proposal_pending_file_deleted(env, team_mod, fake_download):
    env.approvals.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "x"))
    await propose(env)
    assert pending_files(fake_download.dir) == []


async def test_replaced_copy_is_deleted(env, team_mod, fake_download):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5001, "✅"))
    assert stored_files(fake_download.dir) == ["TOR-goal-2.gif"]


async def test_reset_deletes_the_stored_copy(env, team_mod, fake_download):
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    await env.cog.reset.callback(env.cog, interaction(env, 12), GOAL)
    assert stored_files(fake_download.dir) == []


async def test_copy_still_used_elsewhere_is_kept(env, fake_download):
    fake_download.dir.mkdir()
    shared = fake_download.dir / "shared.gif"
    shared.write_bytes(GIF_BYTES)
    await store.set_team_gif(env.db, "TOR", "goal", str(shared))
    await store.set_team_gif(env.db, "TOR", "win", str(shared))
    await env.cog.reset.callback(env.cog, interaction(env, 12), GOAL)
    assert shared.is_file()


async def test_reset_never_deletes_files_outside_the_gif_dir(env, tmp_path):
    builtin = tmp_path / "goal.gif"
    builtin.write_bytes(GIF_BYTES)
    await store.set_team_gif(env.db, "TOR", "goal", str(builtin))
    await env.cog.reset.callback(env.cog, interaction(env, 12), GOAL)
    assert builtin.is_file()


async def test_setup_does_not_override_a_newer_decision(env, fake_download, monkeypatch):
    """A GIF approved while /setup downloads the old link stays (and is kept on disk)."""
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    approved = fake_download.dir / "TOR-goal-9.gif"
    real_download = cog_mod.rehost.download

    async def download_then_approve(http, url, stem):
        path = await real_download(http, url, stem)
        fake_download.dir.mkdir(exist_ok=True)
        approved.write_bytes(GIF_BYTES)
        await store.set_team_gif(env.db, "TOR", "goal", str(approved))
        return path

    monkeypatch.setattr(cog_mod.rehost, "download", download_then_approve)
    env.cog.http = object()
    env.bot.get_cog = lambda name: env.cog
    assert await cog_mod.rehost_step(env.bot, None) is None
    assert await store.team_gifs(env.db, "TOR") == {"goal": str(approved)}
    assert stored_files(fake_download.dir) == ["TOR-goal-9.gif"]


async def test_setup_sweeps_stale_pending_files(env, team_mod, fake_download):
    await propose(env)  # 1: pending, kept
    await propose(env, event=WIN)  # 2: decided below, file lost to a "crash"
    await store.resolve(env.db, 2, rules.DENIED)
    (fake_download.dir / "pending" / "7.gif").write_bytes(GIF_BYTES)  # no such proposal
    env.cog.http = object()
    env.bot.get_cog = lambda name: env.cog
    await cog_mod.rehost_step(env.bot, None)
    assert pending_files(fake_download.dir) == ["1.gif"]


# --- Klipy / Tenor / Giphy page links -------------------------------------------------

KLIPY = "https://klipy.com/gifs/colorado-avalanche-avalanche-55"
KLIPY_MP4 = "https://static.klipy.com/ii/abc/avalanche.mp4"


def unfurls(env, monkeypatch, embed_dict, after=1):
    """Discord adds `embed_dict` to the posted link's message after `after` checks."""
    monkeypatch.setattr(cog_mod, "UNFURL_DELAY", 0)
    original = env.approvals.fetch_message
    checks = []

    async def fetch_message(mid):
        message = await original(mid)
        checks.append(mid)
        if len(checks) >= after and embed_dict is not None:
            message.embeds = [discord.Embed.from_dict(embed_dict)]
        return message

    env.approvals.fetch_message = fetch_message
    return checks


async def test_klipy_page_link_resolved_through_discords_preview(
    env, team_mod, fake_download, monkeypatch
):
    unfurls(
        env,
        monkeypatch,
        {
            "type": "gifv",
            "url": KLIPY,
            "video": {"url": KLIPY_MP4, "proxy_url": "https://images-ext-1.discordapp.net/x.mp4"},
            "thumbnail": {"url": "https://static.klipy.com/ii/abc/still.png"},
        },
        after=2,
    )
    inter = await propose(env, url=KLIPY)
    assert "Proposal #1" in reply_text(inter)
    assert fake_download.calls == [KLIPY_MP4]  # the video, not the page or the still
    preview = env.approvals.messages[5000]
    preview.delete.assert_awaited_once()  # the link posted for its preview is removed
    assert env.approvals.sent[0] == KLIPY
    proposal_msg = env.approvals.messages[5001]
    assert proposal_msg.file_bytes == GIF_BYTES
    assert (await proposal(env.db, 1)).url == KLIPY


async def test_page_link_without_a_preview_is_refused(env, team_mod, fake_download, monkeypatch):
    unfurls(env, monkeypatch, None)
    inter = await propose(env, url=KLIPY)
    assert reply_text(inter) == cog_mod.NOT_DOWNLOADABLE
    assert fake_download.calls == []
    env.approvals.messages[5000].delete.assert_awaited_once()
    assert await store.pending_ids(env.db) == set()


async def test_preview_falls_back_to_discords_proxy(env, team_mod, fake_download, monkeypatch):
    unfurls(
        env,
        monkeypatch,
        {"type": "gifv", "video": {"url": KLIPY_MP4, "proxy_url": "https://proxy/x.mp4"}},
    )
    original = cog_mod.rehost.fetch

    async def fetch(http, url):
        if url == KLIPY_MP4:
            raise httpx.HTTPStatusError("403", request=MagicMock(), response=MagicMock())
        return await original(http, url)

    monkeypatch.setattr(cog_mod.rehost, "fetch", fetch)
    inter = await propose(env, url=KLIPY)
    assert "Proposal #1" in reply_text(inter)
    assert fake_download.calls == ["https://proxy/x.mp4"]


async def test_direct_media_links_skip_the_preview(env, team_mod, fake_download):
    await propose(env, url="https://static.klipy.com/ii/abc/goal.gif")
    assert env.approvals.sent == [None]  # only the proposal itself
    assert fake_download.calls == ["https://static.klipy.com/ii/abc/goal.gif"]
