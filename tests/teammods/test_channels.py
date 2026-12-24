from types import SimpleNamespace
from unittest.mock import AsyncMock

from vezina import names
from vezina.teammods.channels import log_action


def text_channel(name, category=None):
    return SimpleNamespace(name=name, category=category, send=AsyncMock())


async def test_log_action_skips_archived_namesakes():
    """A parked #mod-log or #mod-reports (Archive, Legacy) is never written to:
    the live #mod-log, else the live #mod-reports."""
    archive = SimpleNamespace(name=names.ARCHIVE)
    old_log = text_channel(names.MOD_LOG, archive)
    old_reports = text_channel(names.MOD_REPORTS, SimpleNamespace(name=names.LEGACY))
    reports = text_channel(names.MOD_REPORTS)
    guild = SimpleNamespace(text_channels=[old_log, old_reports, reports])
    await log_action(guild, "muted someone")
    reports.send.assert_awaited_once()
    live_log = text_channel(names.MOD_LOG)
    guild.text_channels.append(live_log)
    await log_action(guild, "lifted it")
    live_log.send.assert_awaited_once()
    old_log.send.assert_not_awaited()
    old_reports.send.assert_not_awaited()
