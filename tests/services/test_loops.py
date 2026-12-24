import asyncio
import logging

import httpx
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


async def test_survive_logs_http_errors_as_one_named_warning(caplog):
    """An NHL API timeout is routine: one warning line naming the error (its
    str() is empty), no traceback; a real bug still gets one."""

    @survive
    async def timeout():
        raise httpx.ReadTimeout("")

    @survive
    async def bug():
        raise KeyError("bad row")

    with caplog.at_level(logging.WARNING, logger="vezina.services.loops"):
        await timeout()
        await bug()
    (http, crash) = caplog.records
    assert http.levelno == logging.WARNING and http.exc_info is None
    assert "ReadTimeout('')" in http.getMessage()
    assert crash.levelno == logging.ERROR and crash.exc_info is not None


async def test_survive_does_not_swallow_cancellation():
    @survive
    async def body():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await body()
