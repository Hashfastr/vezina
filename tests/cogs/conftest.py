"""Fixtures of the moderation cog's test modules (helpers: moderation_helpers.py)."""

import dataclasses
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests import fakes
from tests.cogs.moderation_helpers import (
    BET_PAGE,
    CLEAN,
    EVIL,
    STATS,
    T0,
    WORDS,
    Now,
    fan,
    vt_answer,
)
from tests.fakes import fake_channel, fake_role
from vezina.cogs import moderation as mod
from vezina.config import Config
from vezina.moderation.virustotal import RequestBudget, VirusTotalClient, url_id
from vezina.services.quiet_deletes import QuietDeletes


@pytest.fixture
def moderation_env(db):
    """The Moderation cog (VirusTotal off) in a guild with #mod-reports and
    #general, its author a member of a year."""
    moderator_role = fake_role("Moderator", 500)
    reports = fake_channel("mod-reports", channel_id=900)
    general = fake_channel(channel_id=10)
    author = fan(created_at=T0 - timedelta(days=365))
    guild = fakes.fake_guild(channels=[reports, general], roles=[moderator_role], members=[author])
    bot: Any = SimpleNamespace(
        config=Config(), db=db, add_dynamic_items=MagicMock(), dispatch=MagicMock()
    )
    cog = mod.Moderation(bot, WORDS)
    bot.get_cog = lambda name: cog if name == mod.COG_NAME else None
    return SimpleNamespace(
        cog=cog,
        bot=bot,
        guild=guild,
        reports=reports,
        general=general,
        author=author,
        role=moderator_role,
    )


@pytest.fixture
def vt_env(moderation_env, tmp_path):
    """`moderation_env` with VirusTotal on, answered by an httpx mock: EVIL
    flagged, anything else clean (`down`: HTTP 500); the bet page at
    BET_PAGE ([web] public_url, whose links VirusTotal never gets)."""
    env = moderation_env
    config = Config()
    env.bot.config = dataclasses.replace(
        config,
        bot=dataclasses.replace(config.bot, db_path=str(tmp_path / "vezina.sqlite3")),
        virustotal=dataclasses.replace(
            config.virustotal, api_key="secret", member_lookups_per_hour=3
        ),
        web=dataclasses.replace(config.web, public_url=BET_PAGE),
    )
    env.bot.quiet_deletes = QuietDeletes()
    # discord.py's message cache: what `post` posts (edited in place); a message
    # not in it isn't there to fetch either (deleted)
    env.bot.cached_messages = []
    env.general.fetch_message = AsyncMock(side_effect=fakes.not_found("Unknown Message"))
    env.guild.filesize_limit = 10 * 1024 * 1024
    env.guild.id = 1
    env.bot.get_guild = lambda guild_id: env.guild if guild_id == 1 else None
    cog: Any = mod.Moderation(env.bot, WORDS)  # built with the key set
    cog.fetcher = SimpleNamespace(head=AsyncMock(), download_all=AsyncMock(return_value=[]))
    env.cog = cog
    env.lookups = []
    env.down = False  # VirusTotal answers 500
    env.evil_ids = {url_id(EVIL)}  # the URLs VirusTotal flags, by their id

    def handler(request: httpx.Request) -> httpx.Response:
        env.lookups.append(request.url.path)
        if env.down:
            return httpx.Response(500)
        evil = request.url.path.rsplit("/", 1)[-1] in env.evil_ids
        return httpx.Response(200, json=vt_answer(STATS if evil else CLEAN))

    assert cog.link_scanner is not None
    env.now = now = Now()
    cog.link_scanner._now = now
    env.budget = RequestBudget(
        100,
        500,
        on_spent=cog.on_virustotal_quota_spent,
        today=lambda: now.at.date(),
    )
    cog.link_scanner.client = VirusTotalClient(
        "secret", env.budget, httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return env
