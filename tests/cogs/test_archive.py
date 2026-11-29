from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from tests.fakes import fake_interaction
from vezina.cogs import archive as cog_mod
from vezina.config import Config
from vezina.services.archive import ArchiveIt, DeleteVoice, Relocate


def test_describe():
    assert "Hockey" in cog_mod.describe(Relocate("Hockey"), "x")
    assert "Archived" in cog_mod.describe(ArchiveIt(), "x")
    assert "voice" in cog_mod.describe(DeleteVoice(), "x")


def make_cog():
    bot = SimpleNamespace(config=Config(), db=object(), guilds=[SimpleNamespace(name="g")])
    return cog_mod.Archive(cast(Any, bot)), bot


async def test_archive_command_calls_service():
    cog, _bot = make_cog()
    interaction = fake_interaction(guild=object(), user="mod#1")
    channel = SimpleNamespace(name="old")
    with patch.object(cog_mod, "archive_channel", AsyncMock(return_value=ArchiveIt())) as svc:
        await cast(Any, cog.archive.callback)(cog, interaction, channel, "stale")
    svc.assert_awaited_once()
    assert svc.await_args is not None
    assert svc.await_args.kwargs["config"] is cog.bot.config
    assert svc.await_args.kwargs["spec"].role_names is cog.bot.config.roles
    interaction.followup.send.assert_awaited_once()


async def test_prune_loop_uses_retain_days():
    cog, bot = make_cog()
    with patch.object(cog_mod, "prune_archive", AsyncMock(return_value=[])) as prune:
        await cog.prune.coro(cog)
    prune.assert_awaited_once_with(bot.guilds[0], bot.db, retain_days=14)


async def test_archive_reason_fits_the_audit_log():
    cog, _bot = make_cog()
    interaction = fake_interaction(guild=object(), user="mod#1")
    with patch.object(cog_mod, "archive_channel", AsyncMock(return_value=ArchiveIt())) as svc:
        await cast(Any, cog.archive.callback)(
            cog, interaction, SimpleNamespace(name="c"), "x" * 600
        )
    assert svc.await_args is not None
    assert len(svc.await_args.kwargs["reason"]) <= 512
