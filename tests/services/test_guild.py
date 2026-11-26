from types import SimpleNamespace

from vezina.services.guild import main_guild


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
