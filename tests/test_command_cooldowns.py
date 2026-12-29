"""Member commands that cost an external API call or an image render per use
are paced per member (vezina.services.cooldowns.per_member)."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from discord import app_commands

from vezina.cogs.contracts import Contracts
from vezina.cogs.game_updates import GameUpdates
from vezina.cogs.live import Live
from vezina.cogs.parlays import Parlays
from vezina.cogs.schedule import Schedule
from vezina.cogs.stocks import Stocks

PACED = {
    "/contract": Contracts.contract,
    "/props": Parlays.props_command,  # may spend The Odds API's credits
    "/nextgame": Schedule.nextgame,
    "/schedule": Schedule.schedule,
    "/tv": Schedule.tv,
    "/score": Live.score,
    "/updates": GameUpdates.updates_command,  # turning updates on DMs a confirmation
    "/stocks chart": Stocks.chart_command,
}


@pytest.mark.parametrize("name", sorted(PACED))
async def test_second_use_within_the_cooldown_is_refused(name):
    command = PACED[name]
    now = datetime.now(UTC)
    member = SimpleNamespace(user=SimpleNamespace(id=1), created_at=now)
    other = SimpleNamespace(user=SimpleNamespace(id=2), created_at=now)
    assert all([await check(member) for check in command.checks])
    assert all([await check(other) for check in command.checks])  # per member
    with pytest.raises(app_commands.CommandOnCooldown):
        for check in command.checks:
            await check(member)
