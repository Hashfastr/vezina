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


def test_read_env_file(tmp_path):
    from vezina.config import read_env_file

    p = tmp_path / ".env"
    p.write_text("# c\nDISCORD_TOKEN='abc'\nexport VEZINA_GUILD_ID=\"7\"\n\nBROKEN\nEMPTY=\n")
    assert read_env_file(p) == {"DISCORD_TOKEN": "abc", "VEZINA_GUILD_ID": "7", "EMPTY": ""}
    assert read_env_file(tmp_path / "missing") == {}


def test_env_file_used_and_environment_wins(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text("DISCORD_TOKEN=fromfile\nVEZINA_GUILD_ID=5\n")
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.setenv("VEZINA_GUILD_ID", "9")
    cfg = load_config(tmp_path / "none.toml", env_file=p)
    assert cfg.token == "fromfile"
    assert cfg.bot.guild_id == 9


def test_example_config_lists_every_setting_with_its_default():
    """config.example.toml documents every key, showing the real default."""
    import tomllib
    from dataclasses import asdict
    from pathlib import Path

    from vezina.config import Config

    example = tomllib.loads((Path(__file__).parents[1] / "config.example.toml").read_text())
    defaults = {k: v for k, v in asdict(Config()).items() if k != "token"}
    assert example == defaults


def test_removed_keys_are_ignored_with_a_warning(tmp_path, caplog):
    """A config.toml copied from an older example still boots."""
    p = tmp_path / "c.toml"
    p.write_text("[teammods]\npoll_hours = 48\nmin_turnout = 3\n")
    with caplog.at_level("WARNING", logger="vezina.config"):
        cfg = load_config(p, env={})
    assert cfg.teammods.min_turnout == 3
    assert "poll_hours" in caplog.text
    p.write_text("[games]\npoll_hours = 48\n")  # only where it was removed from
    with pytest.raises(ValueError, match="poll_hours"):
        load_config(p, env={})


def test_bad_poll_timezone_fails_at_load(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[teammods]\npoll_timezone = "America/New_Yrok"\n')
    with pytest.raises(ValueError, match="poll_timezone"):
        load_config(p, env={})
    p.write_text('[teammods]\npoll_timezone = "Europe/Helsinki"\n')
    assert load_config(p, env={}).teammods.poll_timezone == "Europe/Helsinki"


def test_links_off_by_default_and_choices_checked(tmp_path):
    assert load_config(tmp_path / "missing.toml", env={}).links.enabled is False
    p = tmp_path / "c.toml"
    p.write_text('[links]\nenabled = true\nmode = "reply"\ntwitter_proxy = "fixupx.com"\n')
    links = load_config(p, env={}).links
    assert (links.enabled, links.mode, links.twitter_proxy) == (True, "reply", "fixupx.com")
    p.write_text('[links]\nmode = "dm"\n')
    with pytest.raises(ValueError, match="mode"):
        load_config(p, env={})
    p.write_text('[links]\ntwitter_proxy = "nitter.net"\n')
    with pytest.raises(ValueError, match="twitter_proxy"):
        load_config(p, env={})
