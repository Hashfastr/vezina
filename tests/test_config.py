import pytest

from vezina.config import Config, load_config


def test_defaults_without_file(tmp_path):
    cfg = load_config(tmp_path / "missing.toml", env={})
    assert cfg == Config()


def test_file_and_env_override(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[games]\nopen_before_minutes = 15\n[bot]\nguild_id = 1\n")
    cfg = load_config(p, env={"DISCORD_TOKEN": "t", "VEZINA_GUILD_ID": "42"})
    assert cfg.games.open_before_minutes == 15
    assert cfg.bot.guild_id == 42
    assert cfg.token == "t"


def test_unknown_section_rejected(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[nope]\n")
    with pytest.raises(ValueError, match="sections"):
        load_config(p, env={})


def test_unknown_key_rejected(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[games]\ntypo = 1\n")
    with pytest.raises(ValueError, match="typo"):
        load_config(p, env={})
