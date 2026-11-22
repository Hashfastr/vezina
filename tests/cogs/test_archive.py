from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vezina.cogs import archive as cog_mod
from vezina.config import Config
from vezina.services.archive import ArchiveIt, DeleteVoice, Relocate


def test_describe():
    assert "Hockey" in cog_mod.describe(Relocate("Hockey"), "x")
    assert "Archived" in cog_mod.describe(ArchiveIt(), "x")
    assert "voice" in cog_mod.describe(DeleteVoice(), "x")


def make_cog():
    bot = SimpleNamespace(config=Config(), db=object(), guilds=[SimpleNamespace(name="g")])
    return cog_mod.Archive(bot), bot


async def test_archive_command_calls_service():
    cog, _bot = make_cog()
    interaction = SimpleNamespace(
        guild=object(),
        user="mod#1",
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    channel = SimpleNamespace(name="old")
    with patch.object(cog_mod, "archive_channel", AsyncMock(return_value=ArchiveIt())) as svc:
        await cog.archive.callback(cog, interaction, channel, "stale")
    svc.assert_awaited_once()
    assert svc.await_args.kwargs["moderator_role_name"] == "Moderator"
    interaction.followup.send.assert_awaited_once()


async def test_prune_loop_uses_retain_days():
    cog, bot = make_cog()
    with patch.object(cog_mod, "prune_archive", AsyncMock(return_value=[])) as prune:
        await cog.prune.coro(cog)
    prune.assert_awaited_once_with(bot.guilds[0], bot.db, retain_days=14)
