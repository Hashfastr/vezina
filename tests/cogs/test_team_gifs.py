import asyncio
import io
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import av
import discord
import httpx
import pytest
from discord import app_commands
from PIL import Image

from tests.fakes import FakeChannel, fake_interaction, member
from vezina import names
from vezina.cogs import team_gifs as cog_mod
from vezina.config import Config
from vezina.services.cooldowns import Cooldown
from vezina.teamgifs import rehost, rules, store
from vezina.teammods.store import add_team_mod

CFG = Config()
URL = "https://media.tenor.com/abc/goal.gif"
KLIPY = "https://klipy.com/gifs/colorado-avalanche-avalanche-55"


def frames(colour: tuple[int, int, int], count: int, size: int = 8) -> list[Image.Image]:
    """`count` distinct solid frames (identical ones would be merged)."""
    r, g, b = colour
    return [Image.new("RGB", (size, size), ((r + 20 * i) % 256, g, b)) for i in range(count)]


def gif_bytes(colour: tuple[int, int, int] = (200, 0, 0)) -> bytes:
    """A real (tiny, animated) GIF; different colours give different bytes."""
    images = frames(colour, 3)
    out = io.BytesIO()
    images[0].save(out, format="GIF", save_all=True, append_images=images[1:], duration=100, loop=0)
    return out.getvalue()


def webp_bytes() -> bytes:
    images = frames((0, 0, 200), 3)
    out = io.BytesIO()
    images[0].save(out, format="WEBP", save_all=True, append_images=images[1:], duration=100)
    return out.getvalue()


def mp4_bytes(count: int = 10) -> bytes:
    """A real (tiny) MP4 video."""
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as out:
        stream = out.add_stream("mpeg4", rate=30)
        stream.width = stream.height = 16
        stream.pix_fmt = "yuv420p"
        for image in frames((0, 120, 0), count, size=16):
            for packet in stream.encode(av.VideoFrame.from_image(image)):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    return buf.getvalue()


def decodes_as_gif(data: bytes) -> bool:
    with Image.open(io.BytesIO(data)) as image:
        return image.format == "GIF" and getattr(image, "n_frames", 1) > 1


GIF_BYTES = gif_bytes()
MP4 = mp4_bytes()
BOT_ID = 1000
GOAL = app_commands.Choice(name="Goal", value="goal")
WIN = app_commands.Choice(name="Win", value="win")


async def proposal(db, proposal_id) -> store.Proposal:
    p = await store.get_proposal(db, proposal_id)
    assert p is not None
    return p


def quiet_channel(name, cid, category=None):
    """Team GIF posts never ping."""
    return FakeChannel(name, cid, category, first_id=5000, no_pings=True)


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
    approvals = quiet_channel(names.MOD_APPROVALS, 1)
    general = quiet_channel("maple-leafs-general", 2, tor_cat)
    elsewhere = quiet_channel("hockey-talk", 3, SimpleNamespace(name=names.COMMUNITY))
    channels = {c.id: c for c in (approvals, general, elsewhere)}
    members = {
        10: member(10, "Toronto Maple Leafs"),  # team mod (added in tests), a Leafs fan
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
    cog.http = MagicMock(spec=httpx.AsyncClient)  # unused: rehost.fetch is faked
    # most tests propose more than once a minute: see the cooldown's own tests
    cog.cooldown = Cooldown(timedelta(0))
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
    return fake_interaction(user=env.members[uid], guild=env.guild, channel=channel or env.general)


def reply_text(inter):
    """The last private answer, as a response or a followup."""
    text, kwargs = inter.sent[-1]
    assert kwargs["ephemeral"] is True
    return text


async def propose(env, uid=10, event=GOAL, link: str | None = URL, file=None, channel=None):
    inter = interaction(env, uid, channel)
    await env.cog.set_gif.callback(env.cog, inter, event, link, cast(Any, file))
    return inter


def upload(data: bytes, filename="goal.gif", size: int | None = None):
    """A discord.Attachment stand-in."""
    return SimpleNamespace(
        filename=filename,
        size=len(data) if size is None else size,
        read=AsyncMock(return_value=data),
    )


async def propose_upload(env, data: bytes, **kwargs):
    attachment = upload(data, **kwargs)
    return await propose(env, link=None, file=attachment), attachment


PROPOSED = "Proposal sent to the server moderators for approval."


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
    assert reply_text(inter) == PROPOSED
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
    inter = await propose(env, link="http://example.com/a.gif")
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


def fail_reactions(channel):
    """Posting works, but adding the ✅/❌ reactions is refused."""
    send = channel.send

    async def send_without_reactions(*args, **kwargs):
        msg = await send(*args, **kwargs)
        msg.add_reaction.side_effect = discord.HTTPException(MagicMock(status=500), "x")
        return msg

    channel.send = send_without_reactions


async def test_set_reaction_failure_still_answers(env, team_mod):
    fail_reactions(env.approvals)
    inter = await propose(env)
    assert reply_text(inter) == PROPOSED  # the proposal is posted: say so
    assert (await proposal(env.db, 1)).status == rules.PENDING


async def test_reset_request_reaction_failure_still_answers(env, team_mod):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    fail_reactions(env.approvals)
    inter = interaction(env, 10)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    assert reply_text(inter) == "Reset request sent to the server moderators for approval."


async def test_new_proposal_supersedes_pending(env, team_mod):
    await propose(env)
    await propose(env, event=WIN)  # other event, untouched
    await propose(env, link="https://example.com/new.gif")
    first, win, newest = [await proposal(env.db, i) for i in (1, 2, 3)]
    assert (first.status, win.status, newest.status) == ("superseded", "pending", "pending")
    stamped = env.approvals.messages[5000].embeds[0]
    assert {f.name: f.value for f in stamped.fields}["Superseded by"] == "Proposal #3"


async def test_concurrent_proposals_only_supersede_older_ones(env, team_mod):
    """Two proposals made at once: whichever supersede runs first, only the
    older one is superseded (a reset request is a proposal too)."""
    ids = [
        await store.create_proposal(env.db, "TOR", "goal", URL, 10),
        await store.create_proposal(env.db, "TOR", "goal", "", 10, kind=rules.RESET),
        await store.create_proposal(env.db, "TOR", "goal", URL, 10),
    ]
    for pid in reversed(ids):  # the newest proposal's supersede finishing last
        await env.cog.supersede(env.approvals, await proposal(env.db, pid))
    statuses = [(await proposal(env.db, pid)).status for pid in ids]
    assert statuses == [rules.SUPERSEDED, rules.SUPERSEDED, rules.PENDING]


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
    assert "#" not in env.general.sent[-1]  # no proposal number for fans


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
    await propose(env, link="https://example.com/new.gif")
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert await store.team_gifs(env.db, "TOR") == {}


# --- /gifs and /teamgif reset -------------------------------------------------


async def test_show_all_and_one(env):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    inter = interaction(env, 11)
    await env.cog.show.callback(env.cog, inter, None)
    text = reply_text(inter)
    assert f"**Goal**: {URL}" in text and "**Win**: (default: win.gif (built-in))" in text
    assert "**Power play**: (default: powerplay.gif (built-in))" in text
    assert cog_mod.gif_status({}, "goal") == "(default: goal.gif (built-in))"
    inter = interaction(env, 11)
    await env.cog.show.callback(env.cog, inter, WIN)
    assert "Goal" not in reply_text(inter)


async def test_show_names_stored_copies_without_their_path(env, fake_download):
    path = str(fake_download.dir / "TOR-goal-1.gif")
    await store.set_team_gif(env.db, "TOR", "goal", path)
    inter = interaction(env, 11)
    await env.cog.show.callback(env.cog, inter, GOAL)
    assert (
        reply_text(inter) == "Toronto Maple Leafs GIFs:\n**Goal**: TOR-goal-1.gif (approved copy)"
    )
    assert str(fake_download.dir) not in reply_text(inter)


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
    assert reply_text(inter) == "Reset request sent to the server moderators for approval."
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
    assert "reset request was approved" in env.general.sent[-1]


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
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) == "Team GIFs: 1 made postable."
    assert fake_download.calls == [URL]  # local files left alone
    stored = (await store.team_gifs(env.db, "TOR"))["goal"]
    assert stored.endswith("TOR-goal.gif") and Path(stored).read_bytes() == GIF_BYTES
    assert await cog_mod.rehost_step(env.bot, None) is None  # nothing left to copy


# --- Reviewed bytes, pending files, orphan cleanup ---------------------------


async def test_approval_stores_the_reviewed_bytes_not_a_new_download(env, team_mod, fake_download):
    """A host serving different bytes after the proposal can't change what is stored."""
    await propose(env)
    fake_download.served = gif_bytes((0, 0, 255))
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert fake_download.calls == [URL]  # downloaded once, at proposal time
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert Path(stored).read_bytes() == GIF_BYTES == env.approvals.messages[5000].file_bytes
    assert stored_files(fake_download.dir) == ["TOR-goal-1.gif"]
    assert pending_files(fake_download.dir) == []


async def test_set_rejects_a_link_that_is_not_media(env, team_mod, fake_download):
    fake_download.served = b"<html>tenor page</html>"
    inter = await propose(env)
    assert reply_text(inter) == f"That isn't a usable GIF: page, not a file. {cog_mod.MEDIA_KINDS}"
    assert env.approvals.messages == {}
    assert await store.get_proposal(env.db, 1) is None


async def test_set_rejects_a_fake_gif(env, team_mod, fake_download):
    """Starting like a GIF isn't enough: the whole file must decode."""
    fake_download.served = b"GIF89a-not-really"
    inter = await propose(env)
    assert reply_text(inter).startswith("That isn't a usable GIF: ")
    assert env.approvals.messages == {}
    assert await store.get_proposal(env.db, 1) is None
    assert pending_files(fake_download.dir) == []


async def test_set_link_download_failure(env, team_mod, fake_download, monkeypatch):
    async def fetch(http, url):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(cog_mod.rehost, "fetch", fetch)
    inter = await propose(env)
    assert reply_text(inter) == cog_mod.NOT_DOWNLOADABLE
    assert env.approvals.messages == {}


@pytest.mark.parametrize("served", [MP4, webp_bytes()], ids=["mp4", "webp"])
async def test_video_link_becomes_a_gif(env, team_mod, fake_download, served):
    fake_download.served = served
    await propose(env, link="https://example.com/goal.mp4")
    msg = env.approvals.messages[5000]
    assert msg.file.filename == "proposal-1.gif"
    assert msg.embeds[0].image.url == "attachment://proposal-1.gif"
    assert msg.file_bytes is not None and decodes_as_gif(msg.file_bytes)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert stored.endswith("TOR-goal-1.gif")
    assert Path(stored).read_bytes() == msg.file_bytes  # what moderators reviewed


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


async def test_approval_whose_file_vanishes_is_reported(env, team_mod, fake_download, monkeypatch):
    """The file goes between the approval resolving and moving it: no crash,
    nothing stored, and #mod-approvals is told to have it proposed again."""
    await propose(env)
    real_resolve = store.resolve

    async def resolve_then_lose_file(db, pid, status):
        result = await real_resolve(db, pid, status)
        (fake_download.dir / "pending" / f"{pid}.gif").unlink()
        return result

    monkeypatch.setattr(cog_mod.store, "resolve", resolve_then_lose_file)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    assert await store.team_gifs(env.db, "TOR") == {}
    assert "file is gone" in env.approvals.sent[-1] and "propose" in env.approvals.sent[-1]
    assert env.general.sent == []  # the team isn't told it was approved


async def test_setup_sweep_waits_for_a_running_approval(env, team_mod, fake_download, monkeypatch):
    """/setup's sweep starting while an approval is between resolving (no longer
    pending) and moving the file must not delete that file."""
    await propose(env)
    setup_env(env)
    real_resolve = store.resolve
    sweeps = []

    async def resolve_then_sweep(db, pid, status):
        result = await real_resolve(db, pid, status)
        sweeps.append(asyncio.create_task(cog_mod.rehost_step(env.bot, None)))
        await asyncio.sleep(0.05)  # time enough for an unguarded sweep to delete it
        return result

    monkeypatch.setattr(cog_mod.store, "resolve", resolve_then_sweep)
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    await asyncio.gather(*sweeps)
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert Path(stored).read_bytes() == GIF_BYTES
    assert pending_files(fake_download.dir) == []


async def test_conversions_run_one_at_a_time(env, monkeypatch):
    running, most = [], []

    def slow_convert(data, ext):
        running.append(1)
        most.append(len(running))
        time.sleep(0.05)
        running.pop()
        return data, ext

    monkeypatch.setattr(cog_mod.convert, "to_postable", slow_convert)
    await asyncio.gather(*(env.cog.postable(GIF_BYTES, ".gif") for _ in range(3)))
    assert most == [1, 1, 1]


async def test_pending_file_is_written_off_the_event_loop(
    env, team_mod, fake_download, monkeypatch
):
    threads = []
    save = rehost.save_pending

    def recording_save(*args):
        threads.append(threading.current_thread())
        return save(*args)

    monkeypatch.setattr(cog_mod.rehost, "save_pending", recording_save)
    await propose(env)
    assert threads and threads[0] is not threading.main_thread()
    assert pending_files(fake_download.dir) == ["1.gif"]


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
    real_fetch = cog_mod.rehost.fetch

    async def fetch_then_approve(http, url):
        fetched = await real_fetch(http, url)
        fake_download.dir.mkdir(exist_ok=True)
        approved.write_bytes(GIF_BYTES)
        await store.set_team_gif(env.db, "TOR", "goal", str(approved))
        return fetched

    monkeypatch.setattr(cog_mod.rehost, "fetch", fetch_then_approve)
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) is None
    assert await store.team_gifs(env.db, "TOR") == {"goal": str(approved)}
    assert stored_files(fake_download.dir) == ["TOR-goal-9.gif"]


async def test_setup_sweeps_stale_pending_files(env, team_mod, fake_download):
    await propose(env)  # 1: pending, kept
    await propose(env, event=WIN)  # 2: decided below, file lost to a "crash"
    await store.resolve(env.db, 2, rules.DENIED)
    (fake_download.dir / "pending" / "7.gif").write_bytes(GIF_BYTES)  # no such proposal
    setup_env(env)
    await cog_mod.rehost_step(env.bot, None)
    assert pending_files(fake_download.dir) == ["1.gif"]


# --- Page links and uploads --------------------------------------------------


@pytest.mark.parametrize(
    "link", [KLIPY, "https://tenor.com/view/goal-123", "https://giphy.com/gifs/goal-abc"]
)
async def test_gif_page_link_refused(env, team_mod, fake_download, link):
    inter = await propose(env, link=link)
    assert reply_text(inter) == rules.NOT_A_FILE
    assert fake_download.calls == []  # nothing downloaded
    assert env.approvals.messages == {}  # nor posted
    assert await store.get_proposal(env.db, 1) is None


async def test_set_needs_exactly_one_source(env, team_mod, fake_download):
    neither = await propose(env, link=None)
    both = await propose(env, file=upload(GIF_BYTES))
    assert reply_text(neither) == reply_text(both) == cog_mod.ONE_SOURCE
    assert fake_download.calls == []
    assert env.approvals.messages == {}


async def test_uploaded_gif_is_proposed(env, team_mod, fake_download):
    inter, attachment = await propose_upload(env, GIF_BYTES)
    assert reply_text(inter) == PROPOSED
    attachment.read.assert_awaited_once()
    assert fake_download.calls == []
    msg = env.approvals.messages[5000]
    assert msg.file.filename == "proposal-1.gif" and msg.file_bytes == GIF_BYTES
    fields = {f.name: f.value for f in msg.embeds[0].fields}
    assert fields["Proposed"] == "Uploaded file: goal.gif"
    assert (await proposal(env.db, 1)).url == "Uploaded file: goal.gif"
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))
    (stored,) = (await store.team_gifs(env.db, "TOR")).values()
    assert Path(stored).read_bytes() == GIF_BYTES


async def test_uploaded_mp4_becomes_a_gif(env, team_mod, fake_download):
    await propose_upload(env, MP4, filename="goal.mp4")
    msg = env.approvals.messages[5000]
    assert msg.file.filename == "proposal-1.gif"
    assert msg.file_bytes is not None and decodes_as_gif(msg.file_bytes)
    assert pending_files(fake_download.dir) == ["1.gif"]


async def test_oversized_upload_refused_unread(env, team_mod):
    inter, attachment = await propose_upload(env, GIF_BYTES, size=rehost.MAX_INPUT_BYTES + 1)
    assert "larger than 25 MB" in reply_text(inter)
    attachment.read.assert_not_awaited()
    assert env.approvals.messages == {}
    assert await store.get_proposal(env.db, 1) is None


async def test_upload_that_is_not_media_refused(env, team_mod):
    inter, _ = await propose_upload(env, b"just some text", filename="goal.txt")
    assert reply_text(inter) == (
        f"That isn't a usable GIF: it isn't a GIF, MP4, WebP or PNG file. {cog_mod.MEDIA_KINDS}"
    )
    assert env.approvals.messages == {}


async def test_upload_that_cant_be_read(env, team_mod):
    attachment = upload(GIF_BYTES)
    attachment.read.side_effect = discord.HTTPException(MagicMock(status=500), "x")
    inter = await propose(env, link=None, file=attachment)
    assert reply_text(inter) == cog_mod.NOT_DOWNLOADABLE
    assert env.approvals.messages == {}


# --- /setup: make stored GIFs postable -----------------------------------------


def setup_env(env):
    env.cog.http = object()
    env.bot.get_cog = lambda name: env.cog


async def test_setup_converts_a_stored_mp4(env, fake_download):
    fake_download.dir.mkdir()
    old = fake_download.dir / "TOR-goal-3.mp4"
    old.write_bytes(MP4)
    await store.set_team_gif(env.db, "TOR", "goal", str(old))
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) == "Team GIFs: 1 made postable."
    stored = (await store.team_gifs(env.db, "TOR"))["goal"]
    assert stored == str(fake_download.dir / "TOR-goal-3.gif")
    assert decodes_as_gif(Path(stored).read_bytes())
    assert stored_files(fake_download.dir) == ["TOR-goal-3.gif"]  # the MP4 is gone
    assert fake_download.calls == []


async def test_setup_resets_a_stored_page_link(env, fake_download):
    await store.set_team_gif(env.db, "TOR", "goal", KLIPY)
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) == (
        "Team GIFs: 1 GIF page link reset to the default."
    )
    assert await store.team_gifs(env.db, "TOR") == {}
    assert fake_download.calls == []


async def test_setup_downloads_and_converts_a_stored_link(env, fake_download):
    link = "https://example.com/goal.mp4"
    await store.set_team_gif(env.db, "TOR", "goal", link)
    await store.set_team_gif(env.db, "EDM", "win", KLIPY)
    fake_download.served = MP4
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) == (
        "Team GIFs: 1 made postable, 1 GIF page link reset to the default."
    )
    assert fake_download.calls == [link]
    stored = (await store.team_gifs(env.db, "TOR"))["goal"]
    assert stored == str(fake_download.dir / "TOR-goal.gif")
    assert decodes_as_gif(Path(stored).read_bytes())


async def test_setup_leaves_gif_and_png_files_alone(env, fake_download):
    fake_download.dir.mkdir()
    gif = fake_download.dir / "TOR-goal-1.gif"
    gif.write_bytes(GIF_BYTES)
    png = fake_download.dir / "TOR-win-2.png"
    Image.new("RGB", (4, 4)).save(png, format="PNG")
    png_bytes = png.read_bytes()
    await store.set_team_gif(env.db, "TOR", "goal", str(gif))
    await store.set_team_gif(env.db, "TOR", "win", str(png))
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) is None
    assert await store.team_gifs(env.db, "TOR") == {"goal": str(gif), "win": str(png)}
    assert gif.read_bytes() == GIF_BYTES and png.read_bytes() == png_bytes
    assert stored_files(fake_download.dir) == ["TOR-goal-1.gif", "TOR-win-2.png"]


async def test_setup_counts_failures_and_keeps_the_gif(env, fake_download):
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    fake_download.served = b"GIF89a-not-really"
    setup_env(env)
    assert await cog_mod.rehost_step(env.bot, None) == "Team GIFs: 1 failed."
    assert await store.team_gifs(env.db, "TOR") == {"goal": URL}  # retried next /setup
    assert stored_files(fake_download.dir) == []


# --- Re-review of GIFs never reviewed as bytes ------------------------------


async def legacy(env, fake_download, team="TOR", event="goal", name=None, data=GIF_BYTES) -> str:
    """A stored GIF from before reviewed bytes: a rehosted link (`TOR-goal.gif`) or
    a copy the bot downloaded at approval (`TOR-goal-3.gif`, same naming as now)."""
    fake_download.dir.mkdir(exist_ok=True)
    path = fake_download.dir / (name or f"{team}-{event}.gif")
    path.write_bytes(data)
    await store.set_team_gif(env.db, team, event, str(path), reviewed=False)
    return str(path)


async def review_proposal(env, message_id=5000) -> store.Proposal:
    p = await store.proposal_for_message(env.db, message_id)
    assert p is not None
    return p


SENT_ONE = "Team GIFs: 1 sent to #mod-approvals for a re-review."


async def test_review_step_posts_each_unreviewed_gif_once(env, fake_download):
    copy = await legacy(env, fake_download)
    await legacy(env, fake_download, "EDM", "win", "EDM-win-3.gif")  # bot's own download
    fresh = fake_download.dir / "MTL-goal-9.gif"
    fresh.write_bytes(GIF_BYTES)
    await store.set_team_gif(env.db, "MTL", "goal", str(fresh))  # approved from its bytes
    await store.set_team_gif(env.db, "BOS", "win", URL, reviewed=False)  # rehost_step's job
    setup_env(env)

    assert await cog_mod.review_step(env.bot, env.guild) == (
        "Team GIFs: 2 sent to #mod-approvals for a re-review."
    )
    titles = [m.embeds[0].title for m in env.approvals.messages.values()]
    assert titles == [
        "GIF re-review: Edmonton Oilers · Win",
        "GIF re-review: Toronto Maple Leafs · Goal",
    ]
    msg = env.approvals.messages[5001]
    assert msg.file_bytes == GIF_BYTES  # moderators see the stored bytes
    assert msg.embeds[0].image.url == f"attachment://{msg.file.filename}"
    p = await review_proposal(env, 5001)
    assert (p.kind, p.url, p.proposer_id) == (rules.REVIEW, copy, BOT_ID)
    assert f"{p.id}.gif" in pending_files(fake_download.dir)
    assert [c.args[0] for c in msg.add_reaction.await_args_list] == ["✅", "❌"]
    assert await cog_mod.review_step(env.bot, env.guild) is None  # one open review per GIF


async def test_review_approved_keeps_those_bytes_and_is_not_asked_again(env, fake_download):
    copy = await legacy(env, fake_download)
    setup_env(env)
    await cog_mod.review_step(env.bot, env.guild)
    Path(copy).write_bytes(gif_bytes((0, 200, 0)))  # whatever happens to the file now
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))

    p = await review_proposal(env)
    assert p.status == rules.APPROVED
    stored = (await store.team_gifs(env.db, "TOR"))["goal"]
    assert Path(stored).name == f"TOR-goal-{p.id}.gif"
    assert Path(stored).read_bytes() == GIF_BYTES  # the reviewed bytes
    assert not Path(copy).exists()  # the unreviewed copy is gone
    assert pending_files(fake_download.dir) == []
    assert await store.unreviewed_gifs(env.db) == []
    assert env.general.sent == []  # nobody proposed it: the team isn't told
    assert "Approved by" in [f.name for f in env.approvals.messages[5000].embeds[0].fields]
    assert await cog_mod.review_step(env.bot, env.guild) is None


async def test_review_denied_resets_to_the_default(env, fake_download):
    await legacy(env, fake_download)
    setup_env(env)
    await cog_mod.review_step(env.bot, env.guild)
    await env.cog.handle_reaction(payload(env, 13, 5000, "❌"))

    assert await store.team_gifs(env.db, "TOR") == {}
    assert stored_files(fake_download.dir) == []
    assert pending_files(fake_download.dir) == []
    assert env.general.sent == ["The Goal GIF was reset to the default after a moderator review."]


@pytest.mark.parametrize("emoji", ["✅", "❌"])
async def test_review_leaves_a_gif_changed_meanwhile(env, fake_download, emoji):
    await legacy(env, fake_download)
    setup_env(env)
    await cog_mod.review_step(env.bot, env.guild)
    newer = fake_download.dir / "TOR-goal-99.gif"
    newer.write_bytes(gif_bytes((0, 0, 200)))
    await store.set_team_gif(env.db, "TOR", "goal", str(newer))  # e.g. a newer approval
    await env.cog.handle_reaction(payload(env, 12, 5000, emoji))

    assert (await store.team_gifs(env.db, "TOR"))["goal"] == str(newer)
    assert "TOR-goal-99.gif" in stored_files(fake_download.dir)
    assert pending_files(fake_download.dir) == []
    assert "already replaced" in env.approvals.sent[-1]


async def test_team_proposal_does_not_cancel_a_review(env, team_mod, fake_download):
    await legacy(env, fake_download)
    setup_env(env)
    await cog_mod.review_step(env.bot, env.guild)
    await propose(env)  # message 5001: denied below, so the review must still stand
    assert (await review_proposal(env)).status == rules.PENDING
    await env.cog.handle_reaction(payload(env, 12, 5001, "❌"))
    await env.cog.handle_reaction(payload(env, 12, 5000, "❌"))
    assert await store.team_gifs(env.db, "TOR") == {}


async def test_stale_reviews_are_closed_and_asked_again(env, team_mod, fake_download):
    await legacy(env, fake_download)
    setup_env(env)
    await cog_mod.review_step(env.bot, env.guild)
    await propose(env)
    await env.cog.handle_reaction(payload(env, 12, 5001, "✅"))  # a reviewed GIF replaces it
    assert await cog_mod.review_step(env.bot, env.guild) is None  # nothing left to review
    review = await review_proposal(env)
    assert review.status == rules.SUPERSEDED
    assert pending_files(fake_download.dir) == []
    assert "Superseded by" in [f.name for f in env.approvals.messages[5000].embeds[0].fields]


async def test_review_never_posted_is_asked_again(env, fake_download):
    copy = await legacy(env, fake_download)
    stuck = await store.create_proposal(env.db, "TOR", "goal", copy, BOT_ID, kind=rules.REVIEW)
    setup_env(env)  # e.g. the bot stopped between the row and the message
    assert await cog_mod.review_step(env.bot, env.guild) == SENT_ONE
    assert (await proposal(env.db, stuck)).status == rules.FAILED


async def test_review_reaction_failure_still_counts_as_posted(env, fake_download):
    await legacy(env, fake_download)
    setup_env(env)
    fail_reactions(env.approvals)
    assert await cog_mod.review_step(env.bot, env.guild) == SENT_ONE
    assert (await review_proposal(env)).status == rules.PENDING
    await env.cog.handle_reaction(payload(env, 12, 5000, "✅"))  # reacted by hand
    assert await store.unreviewed_gifs(env.db) == []


async def test_deleted_approval_message_closes_the_proposal(env, team_mod, fake_download):
    await propose(env)
    p = await review_proposal(env)
    await env.cog.on_raw_message_delete(cast(Any, SimpleNamespace(message_id=5000)))
    assert (await proposal(env.db, p.id)).status == rules.FAILED
    assert pending_files(fake_download.dir) == []
    await env.cog.on_raw_message_delete(cast(Any, SimpleNamespace(message_id=1)))  # not one


async def test_review_step_without_approvals_channel(env, fake_download):
    await legacy(env, fake_download)
    setup_env(env)
    env.guild.text_channels = [env.general]
    assert await cog_mod.review_step(env.bot, env.guild) == (
        "Team GIFs: 1 need a re-review, but #mod-approvals is missing."
    )
    assert await store.pending_reviews(env.db) == []


async def test_rehosted_link_stays_unreviewed_and_is_reviewed_next(env, fake_download):
    await store.set_team_gif(env.db, "TOR", "goal", URL, reviewed=False)
    setup_env(env)
    await cog_mod.rehost_step(env.bot, None)
    assert await cog_mod.review_step(env.bot, env.guild) == SENT_ONE


def test_review_step_runs_after_rehost():
    assert cog_mod.TeamGifs.setup_steps == (
        (60, cog_mod.rehost_step),
        (61, cog_mod.review_step),
    )


async def test_bulk_deleted_approval_messages_close_their_proposals(env, team_mod, fake_download):
    """A purge of #mod-approvals: no proposal it took can be decided any more,
    and a re-review among them is asked again by the next /setup."""
    await legacy(env, fake_download)
    setup_env(env)
    assert await cog_mod.review_step(env.bot, env.guild) == SENT_ONE  # message 5000
    await propose(env, event=WIN)  # message 5001
    review, proposed = await review_proposal(env, 5000), await review_proposal(env, 5001)
    purge = SimpleNamespace(message_ids={1, 5000, 5001}, channel_id=env.approvals.id, guild_id=77)
    await env.cog.on_raw_bulk_message_delete(cast(Any, purge))
    assert (await proposal(env.db, review.id)).status == rules.FAILED
    assert (await proposal(env.db, proposed.id)).status == rules.FAILED
    assert pending_files(fake_download.dir) == []
    assert await cog_mod.review_step(env.bot, env.guild) == SENT_ONE


# --- who may propose, and how often ---------------------------------------------


async def test_a_fan_bound_team_mod_without_the_team_role_is_refused(env, team_mod):
    """As for /team (teammods.store.may_moderate): a fan-bound team moderator has
    the rights only while holding the team role, which anyone can swap before
    on_member_update revokes the row."""
    env.members[10].roles.clear()
    inter = await propose(env)
    assert "Only Toronto Maple Leafs moderators" in reply_text(inter)
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    reset = interaction(env, 10)
    await env.cog.reset.callback(env.cog, reset, GOAL)
    assert "Only Toronto Maple Leafs moderators" in reply_text(reset)
    assert env.approvals.messages == {}


async def test_a_cross_team_mod_needs_no_team_role(env):
    await add_team_mod(env.db, 10, "TOR", fan_bound=False)
    env.members[10].roles.clear()
    assert reply_text(await propose(env)) == PROPOSED


def cooled(env):
    env.cog.cooldown = Cooldown(timedelta(seconds=cog_mod.TEAMGIF_COOLDOWN))


async def reset_by(env, uid):
    inter = interaction(env, uid)
    await env.cog.reset.callback(env.cog, inter, GOAL)
    return inter


async def test_set_and_reset_share_a_per_member_cooldown(env, team_mod, fake_download):
    """Each proposal downloads and converts up to 25 MB and posts to #mod-approvals."""
    cooled(env)
    await add_team_mod(env.db, 11, "TOR", fan_bound=False)
    assert reply_text(await propose(env)) == PROPOSED
    assert reply_text(await propose(env)).startswith("Slow down: you can use that again in 6")
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    assert reply_text(await reset_by(env, 10)).startswith("Slow down")
    assert reply_text(await propose(env, uid=11)) == PROPOSED  # per member


async def test_a_refused_command_spends_no_cooldown(env, team_mod, fake_download):
    """vezina-9nf.74: refusals (wrong category, no source, a page link, already
    the default) come before the cooldown is charged."""
    cooled(env)
    assert "team's category" in reply_text(await propose(env, channel=env.elsewhere))
    assert reply_text(await propose(env, link=None)) == cog_mod.ONE_SOURCE
    assert "Only" in reply_text(await propose(env, uid=11))
    assert "already uses the default" in reply_text(await reset_by(env, 10))
    assert reply_text(await propose(env)) == PROPOSED


async def test_an_oversized_upload_spends_no_cooldown(env, team_mod, fake_download):
    cooled(env)
    inter, _ = await propose_upload(env, GIF_BYTES, size=rehost.MAX_INPUT_BYTES + 1)
    assert "larger than 25 MB" in reply_text(inter)
    assert reply_text(await propose(env)) == PROPOSED


async def test_a_reset_refused_for_no_approvals_channel_spends_no_cooldown(
    env, team_mod, fake_download
):
    cooled(env)
    await store.set_team_gif(env.db, "TOR", "goal", URL)
    env.guild.text_channels.remove(env.approvals)
    assert "aren't set up" in reply_text(await reset_by(env, 10))
    env.guild.text_channels.append(env.approvals)
    assert "Reset request sent" in reply_text(await reset_by(env, 10))


async def test_server_moderators_have_no_cooldown(env, fake_download):
    """vezina-9nf.74: a server moderator resetting several GIFs doesn't wait."""
    cooled(env)
    for event in ("goal", "win"):
        await store.set_team_gif(env.db, "TOR", event, URL)
        inter = interaction(env, 12)
        await env.cog.reset.callback(env.cog, inter, app_commands.Choice(name=event, value=event))
        assert "reset to the default" in reply_text(inter)
    assert reply_text(await propose(env, uid=12)) == PROPOSED
    assert reply_text(await propose(env, uid=12)) == PROPOSED


async def started_waiting(inter) -> None:
    """Until set_gif has deferred: next it loads the GIF."""
    for _ in range(500):
        if inter.response.done:
            for _ in range(10):  # let it run on as far as it can
                await asyncio.sleep(0)
            return
        await asyncio.sleep(0.01)
    raise AssertionError("set_gif never deferred")


async def test_a_link_is_downloaded_only_with_the_conversion_slot(env, team_mod, fake_download):
    """Proposals waiting for the one conversion slot hold no downloaded bytes."""
    inter = interaction(env, 10)
    async with env.cog.converting:  # another GIF is being converted
        task = asyncio.create_task(env.cog.set_gif.callback(env.cog, inter, GOAL, URL, None))
        await started_waiting(inter)
        assert fake_download.calls == []
    await task
    assert fake_download.calls == [URL]
    assert reply_text(inter) == PROPOSED


async def test_an_upload_is_read_only_with_the_conversion_slot(env, team_mod):
    inter = interaction(env, 10)
    attachment = upload(GIF_BYTES)
    async with env.cog.converting:
        task = asyncio.create_task(
            env.cog.set_gif.callback(env.cog, inter, GOAL, None, cast(Any, attachment))
        )
        await started_waiting(inter)
        attachment.read.assert_not_awaited()
    await task
    attachment.read.assert_awaited_once()
    assert reply_text(inter) == PROPOSED


async def test_proposals_skip_an_archived_mod_approvals(env, team_mod):
    """After archiving #mod-approvals and /setup, proposals go to the fresh one."""
    archived = quiet_channel(names.MOD_APPROVALS, 9, SimpleNamespace(name=names.ARCHIVE))
    env.guild.text_channels.insert(0, archived)
    assert reply_text(await propose(env)) == PROPOSED
    assert archived.messages == {} and 5000 in env.approvals.messages
