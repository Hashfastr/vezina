from types import SimpleNamespace

from vezina.services.guild import (
    approvals_channel,
    live_text_channel,
    live_text_channels,
    main_guild,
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


def test_approvals_channel_is_the_live_mod_approvals():
    staff, archive = SimpleNamespace(name="Staff"), SimpleNamespace(name="Archive")
    parked = SimpleNamespace(name="mod-approvals", category=archive)
    live = SimpleNamespace(name="mod-approvals", category=staff)
    assert approvals_channel(SimpleNamespace(text_channels=[parked, live])) is live
    assert approvals_channel(SimpleNamespace(text_channels=[parked])) is None
