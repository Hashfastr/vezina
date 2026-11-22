import asyncio

import pytest
from discord.ext import tasks

from vezina.services.loops import survive


async def test_survive_logs_and_keeps_loop_running(caplog):
    calls = []

    @tasks.loop(seconds=0.01, count=3)
    @survive
    async def loop():
        calls.append(1)
        raise KeyError("bad row")

    loop.start()
    task = loop.get_task()
    assert task is not None
    await asyncio.wait_for(task, 2)
    assert len(calls) == 3  # a bare tasks.loop would have stopped after the first
    assert "background loop" in caplog.text


async def test_survive_does_not_swallow_cancellation():
    @survive
    async def body():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await body()
