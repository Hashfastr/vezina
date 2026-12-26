from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from vezina.cogs import archive as cog_mod
from vezina.config import Config


def make_cog():
    bot = SimpleNamespace(config=Config(), db=object(), guilds=[SimpleNamespace(name="g")])
    return cog_mod.Archive(cast(Any, bot)), bot


async def test_prune_loop_uses_retain_days():
    cog, bot = make_cog()
    with patch.object(cog_mod, "prune_archive", AsyncMock(return_value=[])) as prune:
        await cog.prune.coro(cog)
    prune.assert_awaited_once_with(bot.guilds[0], bot.db, retain_days=14)
