from vezina.bot import Vezina, make_intents
from vezina.config import Config


def test_intents():
    i = make_intents()
    assert i.members and i.message_content and i.reactions and i.guilds


def test_bot_holds_config():
    cfg = Config()
    assert Vezina(cfg).config is cfg
