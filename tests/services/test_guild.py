from types import SimpleNamespace
from unittest.mock import AsyncMock

from vezina import names
from vezina.services import guild as guild_service
from vezina.services.guild import (
    approvals_channel,
    cache_shows,
    live_text_channel,
    live_text_channels,
    main_guild,
    parked,
)


def bot(guild_id, guilds):
    return SimpleNamespace(
        config=SimpleNamespace(bot=SimpleNamespace(guild_id=guild_id)),
        guilds=guilds,
        get_guild=lambda gid: next((g for g in guilds if g.id == gid), None),
    )


def test_main_guild():
    a, b = SimpleNamespace(id=1), SimpleNamespace(id=2)
    assert main_guild(bot(2, [a, b])) is b
    assert main_guild(bot(3, [a, b])) is None  # configured but not joined
    assert main_guild(bot(0, [a, b])) is a
    assert main_guild(bot(0, [])) is None


def test_live_text_channel_skips_parked_namesakes():
    """After archiving #rules, /setup makes a fresh #rules: lookups by name must
    find that one, not the mods-only copy in Archive (or a Legacy one)."""
    archive, legacy, info = (
        SimpleNamespace(name=n) for n in ("Archive", "Legacy 2", "Information")
    )
    archived = SimpleNamespace(name="rules", category=archive)
    old = SimpleNamespace(name="rules", category=legacy)
    live = SimpleNamespace(name="rules", category=info)
    loose = SimpleNamespace(name="mod-log", category=None)
    guild = SimpleNamespace(text_channels=[archived, old, live, loose])
    assert live_text_channel(guild, "rules") is live
    assert live_text_channel(guild, "mod-log") is loose  # no category: live
    assert live_text_channel(guild, "help") is None
    assert live_text_channels(guild) == [live, loose]
    assert live_text_channel(SimpleNamespace(text_channels=[archived]), "rules") is None


def test_live_text_channel_finds_a_renamed_channel_under_its_former_name():
    """Until /setup renames it, #the-books is found under its former name;
    once renamed (or both exist), the new name wins."""
    stocks, archive = SimpleNamespace(name=names.STOCKS), SimpleNamespace(name="Archive")
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    old = SimpleNamespace(name=former, category=stocks)
    parked_old = SimpleNamespace(name=former, category=archive)
    new = SimpleNamespace(name=names.THE_BOOKS, category=stocks)
    assert live_text_channel(SimpleNamespace(text_channels=[old]), names.THE_BOOKS) is old
    assert live_text_channel(SimpleNamespace(text_channels=[old, new]), names.THE_BOOKS) is new
    assert live_text_channel(SimpleNamespace(text_channels=[parked_old]), names.THE_BOOKS) is None
    # the former name itself is no alias of anything
    assert live_text_channel(SimpleNamespace(text_channels=[new]), former) is None


def test_approvals_channel_is_the_live_mod_approvals():
    staff, archive = SimpleNamespace(name="Staff"), SimpleNamespace(name="Archive")
    parked = SimpleNamespace(name="mod-approvals", category=archive)
    live = SimpleNamespace(name="mod-approvals", category=staff)
    assert approvals_channel(SimpleNamespace(text_channels=[parked, live])) is live
    assert approvals_channel(SimpleNamespace(text_channels=[parked])) is None


def test_parked_categories():
    assert parked(SimpleNamespace(name="Archive"))
    assert parked(SimpleNamespace(name="Legacy 2"))
    assert not parked(SimpleNamespace(name="Hockey"))
    assert not parked(None)  # no category


async def test_cache_shows_polls_until_the_check_holds(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(guild_service.asyncio, "sleep", sleep)
    answers = iter([False, False, True])
    assert await cache_shows(lambda: next(answers))
    assert sleep.await_count == 2
    sleep.reset_mock()
    assert not await cache_shows(lambda: False, tries=3, delay=0.5)
    assert [c.args for c in sleep.await_args_list] == [(0.5,), (0.5,)]  # none after the last
