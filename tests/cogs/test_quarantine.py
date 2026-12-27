"""Moderation cog: SECURITY verdicts quarantine (evidence, urgent ping, renewal)."""

import dataclasses
import io
import zipfile
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.cogs.moderation_helpers import (
    T0,
    fake_interaction,
    fake_message,
    fan,
    report_field,
    staff,
)
from tests.fakes import fake_channel, fake_member
from vezina.cogs import moderation as mod
from vezina.cogs.moderation import buttons, quarantining
from vezina.config import Config
from vezina.moderation import quarantine
from vezina.moderation.actions import QUARANTINE_MINUTES
from vezina.moderation.detectors import Severity
from vezina.moderation.evidence import ZIP_MAX_BYTES, Download, sha256
from vezina.moderation.reports import create_report

MALWARE = b"MZ" + bytes(200)
QUARANTINE = timedelta(minutes=QUARANTINE_MINUTES)


def attachment(name: str, data: bytes = MALWARE) -> Any:
    return SimpleNamespace(filename=name, url=f"https://cdn.example/{name}", size=len(data))


@pytest.fixture
def env(moderation_env, tmp_path):
    config = Config()
    db_path = str(tmp_path / "vezina.sqlite3")
    moderation_env.bot.config = dataclasses.replace(
        config, bot=dataclasses.replace(config.bot, db_path=db_path)
    )
    moderation_env.guild.filesize_limit = 10 * 1024 * 1024
    moderation_env.cog.fetcher = SimpleNamespace(
        head=AsyncMock(return_value=None),
        download_all=AsyncMock(
            side_effect=lambda files, keep: [
                Download(n, len(MALWARE), sha256(MALWARE), MALWARE) for n, _, _ in files
            ]
        ),
        close=AsyncMock(),
    )
    moderation_env.tmp_path = tmp_path
    return moderation_env


def with_files(env, content="", files=()) -> Any:
    message = fake_message(env.author, env.guild, env.general, content)
    message.attachments = list(files)
    return message


def sent(env) -> list[Any]:
    return [c.kwargs | {"args": c.args} for c in env.reports.send.await_args_list]


async def test_executable_quarantines_with_evidence_before_deleting(env):
    deleted = env.general.get_partial_message.return_value.delete

    async def download_all(files, keep):
        deleted.assert_not_awaited()  # evidence first: CDN links die with the message
        assert keep == env.guild.filesize_limit
        return [Download(n, len(MALWARE), sha256(MALWARE), MALWARE) for n, _, _ in files]

    env.cog.fetcher.download_all.side_effect = download_all
    msg = with_files(env, "free nitro https://evil.example/x", [attachment("nitro.exe")])
    await env.cog.on_message(msg)

    assert env.author.timeout.await_args.args[0] == QUARANTINE
    deleted.assert_awaited_once()
    report, proof = sent(env)
    assert report["content"].startswith("<@&500> 🚨 **Security alert**")
    assert report["allowed_mentions"].roles == [env.role]
    report_id = int(report["view"].children[0].custom_id.split(":")[2])
    assert await report_field(env.bot.db, report_id, "severity") == "security"
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)

    text = proof["args"][0]
    assert f"report #{report_id}" in text and sha256(MALWARE) in text
    assert "evil[.]example" in text and "evil.example" not in text
    assert proof["allowed_mentions"].roles is False
    (zip_file,) = proof["files"]
    assert zip_file.filename == f"evidence-{report_id}.zip"
    archive = zipfile.ZipFile(io.BytesIO(zip_file.fp.read()))
    archive.setpassword(b"infected")
    assert archive.read("01_nitro.exe") == MALWARE

    saved = list((env.tmp_path / "evidence").iterdir())
    assert len(saved) == 1 and saved[0].name.endswith(f"-report{report_id}-42.zip")

    dm = env.author.send.await_args.args[0]
    assert "until a moderator reviews it" in dm and "hacked" in dm


async def test_security_alerts_always_ping(env):
    other = fan(43)
    env.guild.members.append(other)
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    await env.cog.on_message(fake_message(other, env.guild, env.general, "https://x.example/a.zip"))
    contents = [c.get("content") for c in sent(env)]
    assert len(contents) == 3  # HIGH report, SECURITY report, evidence (the link)
    assert contents[0] == "<@&500>"
    assert contents[1].startswith("<@&500> 🚨")  # within a minute of the last ping


async def test_disguised_file_is_sniffed(env):
    env.cog.fetcher.head.return_value = MALWARE
    msg = with_files(env, "cute", [attachment("cat.png")])
    await env.cog.on_message(msg)
    env.cog.fetcher.head.assert_awaited_once_with("https://cdn.example/cat.png")
    assert env.author.timeout.await_args.args[0] == QUARANTINE
    assert "disguised_file" in sent(env)[0]["embed"].fields[0].value


async def test_sniff_failure_lets_the_message_through(env):
    env.cog.fetcher.head.side_effect = RuntimeError("boom")
    msg = with_files(env, "cute", [attachment("cat.png", b"\x89PNG")])
    await env.cog.on_message(msg)
    env.author.timeout.assert_not_awaited()
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, msg)


async def test_named_programs_are_not_fetched_to_sniff(env):
    await env.cog.on_message(with_files(env, "", [attachment("setup.exe")]))
    env.cog.fetcher.head.assert_not_awaited()


async def test_channel_hop_deletes_everywhere_and_keeps_every_file(env):
    channels = [env.general, fake_channel(channel_id=11), fake_channel(channel_id=12)]
    env.guild.get_channel_or_thread.side_effect = {c.id: c for c in channels}.get
    messages = []
    for i, channel in enumerate(channels):
        message = fake_message(env.author, env.guild, channel, f"hi https://x.example/{i}")
        message.attachments = [attachment(f"pic{i}.png", b"\x89PNG")]
        message.created_at = T0 + timedelta(seconds=i)
        messages.append(message)
    env.bot.cached_messages = messages[:1]  # the second one has to be fetched
    channels[1].fetch_message = AsyncMock(return_value=messages[1])
    for message in messages:
        await env.cog.on_message(message)

    for channel, message in zip(channels, messages, strict=True):
        channel.get_partial_message.assert_any_call(message.id)
    files = env.cog.fetcher.download_all.await_args.args[0]
    assert [f[0] for f in files] == ["pic2.png", "pic0.png", "pic1.png"]
    report, proof = sent(env)
    assert "channel_hop" in report["embed"].fields[0].value
    assert all(f"x[.]example/{i}" in proof["args"][0] for i in range(3))


async def test_failed_evidence_still_deletes_and_reports(env):
    env.cog.fetcher.download_all.side_effect = RuntimeError("cdn down")
    await env.cog.on_message(with_files(env, "", [attachment("setup.exe")]))
    env.general.get_partial_message.return_value.delete.assert_awaited_once()
    (report,) = sent(env)
    assert any(f.name == "Problems" for f in report["embed"].fields)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_long_link_lists_go_in_a_text_file(env):
    links = " ".join(f"https://x.example/{'a' * 40}{i}.zip" for i in range(60))
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, links))
    proof = sent(env)[1]
    assert len(proof["args"][0]) <= 2000 and "list attached" in proof["args"][0]
    assert [f.filename for f in proof["files"]] == ["evidence.txt"]


async def quarantined_report(env) -> int:
    await env.cog.on_message(with_files(env, "", [attachment("setup.exe")]))
    return int(sent(env)[0]["view"].children[0].custom_id.split(":")[2])


async def test_unmute_ends_the_quarantine(env):
    rid = await quarantined_report(env)
    interaction = fake_interaction(env, staff(7, env.role, moderate_members=True))
    await buttons.handle_report_action(interaction, "unmute", rid, 42)
    assert env.author.timeout.await_args.args[0] is None
    assert not await quarantine.is_quarantined(env.bot.db, 42)


async def test_failed_unmute_keeps_the_quarantine(env):
    rid = await quarantined_report(env)
    env.author.timeout.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    interaction = fake_interaction(env, staff(7, env.role, moderate_members=True))
    await buttons.handle_report_action(interaction, "unmute", rid, 42)
    assert await quarantine.is_quarantined(env.bot.db, 42)
    assert await report_field(env.bot.db, rid, "status") == "open"


async def test_ban_ends_and_keep_keeps_the_quarantine(env):
    rid = await quarantined_report(env)
    keep = fake_interaction(env, staff(7, env.role, moderate_members=True))
    await buttons.handle_report_action(keep, "keep", rid, 42)
    assert env.author.timeout.await_args.args[0] == QUARANTINE  # not keep_muted_hours
    assert await quarantine.is_quarantined(env.bot.db, 42)

    rid2 = await create_report(env.bot.db, 42, Severity.SECURITY, "x", 1)
    ban = fake_interaction(env, staff(8, env.role, administrator=True))
    await buttons.handle_report_action(ban, "ban", rid2, 42)
    env.guild.ban.assert_awaited_once()
    assert not await quarantine.is_quarantined(env.bot.db, 42)


async def test_renewal_loop_keeps_the_timeout_going(env):
    await quarantine.add(env.bot.db, 42, None)
    env.bot.config = dataclasses.replace(
        env.bot.config, bot=dataclasses.replace(env.bot.config.bot, guild_id=1)
    )
    env.bot.get_guild = lambda gid: env.guild
    env.author.timed_out_until = discord.utils.utcnow() + timedelta(days=20)
    await env.cog.renew_quarantines.coro(env.cog)
    env.author.timeout.assert_not_awaited()
    env.author.timed_out_until = discord.utils.utcnow() + timedelta(hours=3)
    await env.cog.renew_quarantines.coro(env.cog)
    assert env.author.timeout.await_args.args[0] == QUARANTINE
    env.author.timeout.side_effect = discord.HTTPException(MagicMock(status=500), "down")
    await env.cog.renew_quarantines.coro(env.cog)  # logged, not raised


async def test_rejoining_member_is_muted_again(env):
    await env.cog.on_member_join(env.author)
    env.author.timeout.assert_not_awaited()
    await quarantine.add(env.bot.db, 42, None)
    await env.cog.on_member_join(env.author)
    assert env.author.timeout.await_args.args[0] == QUARANTINE


async def test_timeout_lifted_by_hand_ends_the_quarantine(env):
    await quarantine.add(env.bot.db, 42, None)
    before, after = fake_member(42), fake_member(42)
    before.is_timed_out.return_value, after.is_timed_out.return_value = True, True
    await env.cog.on_member_update(before, after)  # renewed: still timed out
    assert await quarantine.is_quarantined(env.bot.db, 42)
    after.is_timed_out.return_value = False
    await env.cog.on_member_update(before, after)
    assert not await quarantine.is_quarantined(env.bot.db, 42)


async def test_cog_load_starts_and_unload_stops_the_renewal(env):
    env.bot.remove_dynamic_items = MagicMock()
    env.bot.wait_until_ready = AsyncMock()
    await env.cog.cog_load()
    assert env.cog.renew_quarantines.is_running()
    await env.cog.cog_unload()
    env.cog.fetcher.close.assert_awaited_once()


async def test_refused_zip_still_posts_hashes(env):
    refused = discord.HTTPException(MagicMock(status=413), "too large")

    async def send(*args, **kwargs):
        if kwargs.get("files"):
            raise refused

    env.reports.send.side_effect = send
    await env.cog.on_message(with_files(env, "", [attachment("setup.exe")]))
    last = env.reports.send.await_args
    assert sha256(MALWARE) in last.args[0] and "files not attached" in last.args[0]


async def test_files_are_deleted_before_the_slow_encryption(env, monkeypatch):
    deleted = env.general.get_partial_message.return_value.delete
    real = quarantining.build_evidence

    def build(*args):
        deleted.assert_awaited_once()  # downloaded, deleted, only then encrypted
        return real(*args)

    monkeypatch.setattr(quarantining, "build_evidence", build)
    await env.cog.on_message(with_files(env, "", [attachment("x.exe")]))
    assert len(sent(env)) == 2


async def test_renewal_never_undoes_an_unmute_since_the_list_was_read(env, monkeypatch):
    """The quarantined ids are read once per run: an Unmute landing before the
    member's turn (quarantine lifted, timeout removed) must not be undone."""
    env.bot.config = dataclasses.replace(
        env.bot.config, bot=dataclasses.replace(env.bot.config.bot, guild_id=1)
    )
    env.bot.get_guild = lambda gid: env.guild

    async def listed_before_the_unmute(db):
        return {42}

    monkeypatch.setattr(quarantine, "quarantined_ids", listed_before_the_unmute)
    env.author.timed_out_until = None  # the Unmute removed it; no quarantine row left
    await env.cog.renew_quarantines.coro(env.cog)
    env.author.timeout.assert_not_awaited()


async def test_evidence_is_capped_on_a_boosted_server(env):
    """A 100 MiB upload limit: files are kept (and encrypted, ~1 s/MiB) only
    up to ZIP_MAX_BYTES; bigger ones aren't downloaded, so the message goes."""
    env.guild.filesize_limit = 100 * 1024 * 1024
    await env.cog.on_message(with_files(env, "", [attachment("setup.exe")]))
    assert env.cog.fetcher.download_all.await_args.kwargs["keep"] == ZIP_MAX_BYTES


def evidence_posted_as_text(env) -> list[str]:
    """What went to #mod-reports with no files and no buttons (not the report)."""
    calls = env.reports.send.await_args_list
    return [c.args[0] for c in calls if not {"files", "view"} & c.kwargs.keys()]


async def test_refused_evidence_file_still_posts_every_hash_and_link(env):
    """The listing moved into evidence.txt is refused with the ZIP: the
    fallback posts it as text, in messages of at most 2000 characters."""
    refused = discord.HTTPException(MagicMock(status=413), "too large")

    async def send(*args, **kwargs):
        if kwargs.get("files"):
            raise refused

    env.reports.send.side_effect = send
    links = " ".join(f"https://x.example/{'a' * 40}{i}.zip" for i in range(60))
    msg = with_files(env, links, [attachment("setup.exe")])
    await env.cog.on_message(msg)
    posts = evidence_posted_as_text(env)
    assert 1 < len(posts) <= quarantining.EVIDENCE_POSTS_MAX
    assert all(len(p) <= 2000 for p in posts)
    assert "files not attached" in posts[0]
    listed = "".join(posts)
    assert sha256(MALWARE) in listed
    assert all(f"x[.]example/{'a' * 40}{i}[.]zip" in listed for i in range(60))


async def test_evidence_posted_as_text_is_capped(env):
    refused = discord.HTTPException(MagicMock(status=403), "Missing Permissions")

    async def send(*args, **kwargs):
        if kwargs.get("files"):
            raise refused

    env.reports.send.side_effect = send
    links = " ".join(f"https://x.example/{'a' * 60}{i}.zip" for i in range(200))
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, links))
    posts = evidence_posted_as_text(env)
    assert len(posts) == quarantining.EVIDENCE_POSTS_MAX
    assert posts[-1].startswith("(+") and "journal" in posts[-1]
