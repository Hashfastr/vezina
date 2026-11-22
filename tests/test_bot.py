from vezina.bot import Vezina, cog_modules, make_intents
from vezina.config import Config


def test_intents():
    i = make_intents()
    assert i.members and i.message_content and i.reactions and i.guilds


def test_bot_holds_config():
    cfg = Config()
    assert Vezina(cfg).config is cfg


def test_cog_modules_are_namespaced():
    assert all(m.startswith("vezina.cogs.") for m in cog_modules())


def test_invite_url_has_bot_scope():
    from vezina.bot import invite_url

    url = invite_url(123)
    assert "client_id=123" in url and "scope=bot+applications.commands" in url


def test_guild_problem():
    from vezina.bot import guild_problem

    assert guild_problem(0, []) is None
    assert guild_problem(5, [5, 6]) is None
    assert "not a member" in guild_problem(5, [6])


def test_invite_is_least_privilege():
    import discord

    from vezina.bot import BOT_PERMISSIONS, invite_url

    assert not BOT_PERMISSIONS.administrator
    assert f"permissions={BOT_PERMISSIONS.value}" in invite_url(1)
    assert discord.Permissions(manage_roles=True, manage_webhooks=True) <= BOT_PERMISSIONS
