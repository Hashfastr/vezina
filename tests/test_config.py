import pytest

from vezina.config import Config, RolesConfig, VirusTotalConfig, load_config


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


def test_unreadable_env_file_is_skipped(tmp_path, monkeypatch):
    # production: .env is root-only and systemd's EnvironmentFile supplies it
    from vezina import config

    p = tmp_path / ".env"
    p.write_text("DISCORD_TOKEN=abc\n")

    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(config.Path, "read_text", denied)
    assert config.read_env_file(p) == {}
    monkeypatch.setenv("DISCORD_TOKEN", "from-systemd")
    assert config.load_config(tmp_path / "none.toml", env_file=p).token == "from-systemd"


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
    import json
    import tomllib
    from dataclasses import asdict
    from pathlib import Path

    from vezina.config import Config

    example = tomllib.loads((Path(__file__).parents[1] / "config.example.toml").read_text())
    defaults = {k: v for k, v in asdict(Config()).items() if k != "token"}
    assert example == json.loads(json.dumps(defaults))  # tuples are TOML arrays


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


@pytest.mark.parametrize(
    ("toml", "match"),
    [
        ('[bot]\nguild_id = "123"\n', "guild_id: expected int, got str"),
        ('[roles]\nmoderator_id = "77"\n', "moderator_id: expected int"),
        ("[links]\nenabled = 1\n", "enabled: expected bool"),
        ("[games]\nopen_before_minutes = true\n", "expected int, got bool"),
        ("[roles]\nmoderator = 5\n", "moderator: expected str"),
        ("[roles]\nadmin = 1\n", "admin: expected str"),
        ("[games]\nopen_before_minutes = -5\n", "0 or more"),
        ("[games]\nlive_poll_seconds = 0\n", "greater than 0"),
        ("[feeds]\npoll_minutes = 0\n", "greater than 0"),
        ("[games]\nevents_reserve = 100\n", "events_reserve: must be under 100"),
        ("bot = 5\n", r"\[bot\] must be a table"),
    ],
)
def test_wrong_types_and_ranges_fail_at_load(tmp_path, toml, match):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ValueError, match=match):
        load_config(p, env={})


@pytest.mark.parametrize(
    ("toml", "match"),
    [
        # 1: every message would be spam / a cross-channel burst (auto-mute)
        ("[moderation]\nspam_messages = 1\n", "spam_messages: must be at least 2"),
        ("[moderation]\nburst_channels = 1\n", "burst_channels: must be at least 2"),
        ("[moderation]\nspam_window_seconds = 0\n", "greater than 0"),
        ("[moderation]\nburst_window_seconds = 0\n", "greater than 0"),
        # Discord's timeouts: 1 minute to 28 days
        ("[moderation]\ntimeout_minutes = 0\n", "timeout_minutes: must be from 1 to 40320"),
        ("[moderation]\ntimeout_minutes = 40321\n", "timeout_minutes: must be from 1 to 40320"),
        ("[moderation]\nkeep_muted_hours = 0\n", "keep_muted_hours: must be from 1 to 672"),
        ("[moderation]\nkeep_muted_hours = 673\n", "keep_muted_hours: must be from 1 to 672"),
        # 0 would delete at once what is kept for a while
        ("[privacy]\nretain_departed_days = 0\n", "retain_departed_days: must be at least 1"),
        ("[archive]\nretain_days = 0\n", "retain_days: must be at least 1"),
        ("[virustotal]\nclean_cache_days = 0\n", "clean_cache_days: must be from 1 to 30"),
        ("[virustotal]\nclean_cache_days = 31\n", "clean_cache_days: must be from 1 to 30"),
        ("[virustotal]\nrequests_per_day = 0\n", "requests_per_day: must be greater than 0"),
        ('[bot]\nlog_level = "VERBOSE"\n', "log_level: 'VERBOSE' is not one of"),
    ],
)
def test_values_that_break_a_feature_fail_at_load(tmp_path, toml, match):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ValueError, match=match):
        load_config(p, env={})


def test_bounds_are_inclusive_and_level_names_case_insensitive(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[bot]\nlog_level = "debug"\n'
        "[moderation]\nspam_messages = 2\nburst_channels = 2\n"
        "timeout_minutes = 40320\nkeep_muted_hours = 672\n"
        "[privacy]\nretain_departed_days = 1\n[archive]\nretain_days = 1\n"
        "[virustotal]\nclean_cache_days = 30\n"
    )
    cfg = load_config(p, env={})
    assert cfg.bot.log_level == "debug"
    assert (cfg.moderation.timeout_minutes, cfg.moderation.keep_muted_hours) == (40320, 672)
    assert (cfg.privacy.retain_departed_days, cfg.archive.retain_days) == (1, 1)


def test_a_directory_in_place_of_config_toml_fails_clearly(tmp_path):
    """podman compose creates a directory for a missing bind-mounted config.toml."""
    (tmp_path / "config.toml").mkdir()
    with pytest.raises(ValueError, match="is a directory, not a config file"):
        load_config(tmp_path / "config.toml", env={})
    (tmp_path / "empty.toml").write_text("")
    assert load_config(tmp_path / "empty.toml", env={}) == Config()


def test_game_events_leave_slots_free_by_default(tmp_path):
    assert load_config(tmp_path / "none.toml", env={}).games.events_reserve == 10
    p = tmp_path / "c.toml"
    p.write_text("[games]\nevents_reserve = 99\n")
    assert load_config(p, env={}).games.events_reserve == 99


def test_events_reserve_unchecked_when_game_events_are_off(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[games]\nevents_enabled = false\nevents_reserve = 100\n")
    assert load_config(p, env={}).games.events_enabled is False


def test_ints_are_accepted_for_float_settings_and_zero_where_it_means_off(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[games]\nlive_poll_seconds = 3\nopen_before_minutes = 0\n")
    games = load_config(p, env={}).games
    assert (games.live_poll_seconds, games.open_before_minutes) == (3, 0)


def test_db_path_env_overrides_the_file(tmp_path):
    # the container sets VEZINA_DB_PATH: a config.toml copied from the example
    # (db_path = "vezina.sqlite3") must not put the database off its volume
    p = tmp_path / "c.toml"
    p.write_text('[bot]\ndb_path = "vezina.sqlite3"\n')
    env = {"VEZINA_DB_PATH": " /app/var/vezina.sqlite3 ", "VEZINA_GUILD_ID": "42"}
    cfg = load_config(p, env=env)
    assert cfg.bot.db_path == "/app/var/vezina.sqlite3"
    assert cfg.bot.guild_id == 42
    assert load_config(p, env={"VEZINA_DB_PATH": ""}).bot.db_path == "vezina.sqlite3"


def test_bad_guild_id_env_fails_clearly(tmp_path):
    with pytest.raises(ValueError, match="VEZINA_GUILD_ID"):
        load_config(tmp_path / "none.toml", env={"VEZINA_GUILD_ID": "my-server"})
    assert load_config(tmp_path / "none.toml", env={"VEZINA_GUILD_ID": " 42 "}).bot.guild_id == 42


def test_exile_user_ids(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[exile]\nuser_ids = [123, 456]\n")
    assert load_config(p, env={}).exile.user_ids == (123, 456)
    p.write_text('[exile]\nuser_ids = ["123"]\n')
    with pytest.raises(ValueError, match="user IDs"):
        load_config(p, env={})
    p.write_text("[exile]\nuser_ids = 123\n")
    with pytest.raises(ValueError, match="expected array"):
        load_config(p, env={})


def test_moderator_ids_list_every_moderator_role_after_the_main_one(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[roles]\nmoderator_id = 77\nmoderator_ids = [88, 77, 99, 88]\n")
    roles = load_config(p, env={}).roles
    assert roles.moderator_ids == (88, 77, 99, 88)
    assert roles.moderator_role_ids == (77, 88, 99)  # the main one first, no repeats
    p.write_text("[roles]\nmoderator_ids = [88]\n")
    assert load_config(p, env={}).roles.moderator_role_ids == (88,)
    for bad, match in (
        ("moderator_ids = [0]", "moderator_ids: expected role IDs"),
        ("moderator_ids = [-5]", "moderator_ids: expected role IDs"),
        ('moderator_ids = ["88"]', "moderator_ids: expected role IDs"),
        ("moderator_ids = [true]", "moderator_ids: expected role IDs"),
        ("moderator_ids = 88", "moderator_ids: expected array"),
    ):
        p.write_text(f"[roles]\n{bad}\n")
        with pytest.raises(ValueError, match=match):
            load_config(p, env={})


def test_a_config_without_moderator_ids_is_unchanged(tmp_path):
    """An older config.toml (one moderator role, by ID or by name) loads as before."""
    p = tmp_path / "c.toml"
    p.write_text('[roles]\nmoderator = "Bettmens"\nmoderator_id = 1507949318768693328\n')
    roles = load_config(p, env={}).roles
    assert roles.moderator_ids == ()
    assert roles.moderator_role_ids == (1507949318768693328,)
    assert RolesConfig().moderator_role_ids == ()  # matched by name


def test_admin_role_name_defaults_to_bettmens_and_is_configurable(tmp_path):
    assert load_config(tmp_path / "missing.toml", env={}).roles.admin == "Bettmens"
    p = tmp_path / "c.toml"
    p.write_text('[roles]\nadmin = "Admins"\n')
    assert load_config(p, env={}).roles.admin == "Admins"


def test_virustotal_off_by_default_key_from_env_and_threshold_checked(tmp_path):
    assert load_config(tmp_path / "none.toml", env={}).virustotal.api_key == ""
    p = tmp_path / "c.toml"
    p.write_text('[virustotal]\napi_key = "from-file"\nskip_domains = [" Example.org "]\n')
    vt = load_config(p, env={}).virustotal
    assert vt.api_key == "from-file" and vt.skip_domains == ("example.org",)
    assert load_config(p, env={"VIRUSTOTAL_API_KEY": " k "}).virustotal.api_key == "k"
    assert (vt.clean_cache_days, vt.min_malicious, vt.member_lookups_per_hour) == (1, 0, 10)
    assert vt.member_requests_per_day == 50  # a tenth of the free daily quota
    assert vt.threshold == 10  # engines flagging it: VirusTotal's "10/94"
    # the free public API's quotas
    assert (vt.requests_per_minute, vt.requests_per_day, vt.requests_per_month) == (4, 500, 15500)
    p.write_text("[virustotal]\nmin_malicious = 5\nmember_lookups_per_hour = 20\n")
    vt = load_config(p, env={}).virustotal
    assert (vt.min_malicious, vt.member_lookups_per_hour) == (5, 20)
    for bad in (
        "threshold = 0",
        "threshold = 0.25",
        "threshold = true",
        "requests_per_minute = 0",
        "requests_per_month = 0",
        "member_lookups_per_hour = 0",
        "member_requests_per_day = 0",
        "min_malicious = -1",
        "rescan_clean_after_hours = 0",
        "rescan_clean_after_hours = 1.5",
        "rescan_flagged_after_days = -1",
        "rescan_flagged_after_days = true",
    ):
        p.write_text(f"[virustotal]\n{bad}\n")
        with pytest.raises(ValueError, match="virustotal"):
            load_config(p, env={})


def test_virustotal_rescan_ages(tmp_path):
    p = tmp_path / "c.toml"
    # a v1.0 / earlier 1.1 [virustotal] without them: the defaults
    p.write_text('[virustotal]\napi_key = "k"\nthreshold = 10\nclean_cache_days = 1\n')
    vt = load_config(p, env={}).virustotal
    assert (vt.rescan_clean_after_hours, vt.rescan_flagged_after_days) == (24, 0)
    p.write_text("[virustotal]\nrescan_clean_after_hours = 6\nrescan_flagged_after_days = 30\n")
    vt = load_config(p, env={}).virustotal
    assert (vt.rescan_clean_after_hours, vt.rescan_flagged_after_days) == (6, 30)
    with pytest.raises(ValueError, match="rescan_clean_after_hours"):
        VirusTotalConfig(rescan_clean_after_hours=0)
    with pytest.raises(ValueError, match="rescan_flagged_after_days"):
        VirusTotalConfig(rescan_flagged_after_days=-1)


def test_repr_hides_the_discord_token_and_virustotal_key(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[virustotal]\napi_key = "vt-secret-key"\n')
    cfg = load_config(p, env={"DISCORD_TOKEN": "discord-secret-token"})
    assert cfg.token == "discord-secret-token"
    assert cfg.virustotal.api_key == "vt-secret-key"
    for text in (repr(cfg), str(cfg), repr(cfg.virustotal)):
        assert "discord-secret-token" not in text and "vt-secret-key" not in text
