from types import SimpleNamespace
from unittest.mock import MagicMock

from vezina.services.setup_lock import setup_lock


async def test_one_lock_per_bot_kept_on_the_bot():
    """Kept on the bot, so a reloaded cog module finds the same lock."""
    bot, other = SimpleNamespace(), SimpleNamespace()
    lock = setup_lock(bot)
    assert setup_lock(bot) is lock and bot.setup_lock is lock
    assert setup_lock(other) is not lock
    async with lock:
        assert setup_lock(bot).locked() and not setup_lock(other).locked()


def test_a_mock_bot_gets_a_real_lock():
    assert not setup_lock(MagicMock()).locked()
