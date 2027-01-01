from dataclasses import fields

import pytest

from vezina.config import (
    BOUNDS,
    MAX_LEGS,
    MAX_PRAISE_CONTEXT,
    POSITIVE,
    Config,
    RolesConfig,
    VirusTotalConfig,
    load_config,
)


def test_range_checks_name_real_settings():
    """A typo in POSITIVE or BOUNDS would silently skip its check."""
    real = {
        f"{section.name}.{setting.name}"
        for section in fields(Config)
        if section.name != "token"
        for setting in fields(getattr(Config(), section.name))
    }
    assert sorted(POSITIVE - real) == []
    assert sorted(set(BOUNDS) - real) == []
    assert sorted(POSITIVE & set(BOUNDS)) == []  # BOUNDS wins: a POSITIVE entry would be dead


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

    from vezina.config import ENV_ONLY, Config

    example = tomllib.loads((Path(__file__).parents[1] / "config.example.toml").read_text())
    defaults = {k: v for k, v in asdict(Config()).items() if k != "token"}
    for section, secrets in ENV_ONLY.items():  # .env only: config.toml may not set them
        for key in secrets:
            del defaults[section][key]
    assert example == json.loads(json.dumps(defaults))  # tuples are TOML arrays


def test_removed_keys_are_ignored_with_a_warning(tmp_path, caplog):
    """A config.toml copied from an older example still boots."""
    p = tmp_path / "c.toml"
    p.write_text('[games]\nplaceholder_gif = "https://example.com/x.gif"\nevents_days = 7\n')
    with caplog.at_level("WARNING", logger="vezina.config"):
        cfg = load_config(p, env={})
    assert cfg.games.events_days == 7
    assert "placeholder_gif" in caplog.text
    p.write_text('[teammods]\nplaceholder_gif = "x"\n')  # only where it was removed from
    with pytest.raises(ValueError, match="placeholder_gif"):
        load_config(p, env={})


def test_removed_women_in_hockey_role_key_is_ignored_with_a_warning(tmp_path, caplog):
    """vezina-ll0: the role left the layout with #women-in-hockey (1.2)."""
    p = tmp_path / "c.toml"
    p.write_text('[roles]\nwomen_in_hockey = "Women in Hockey"\nnews = "News"\n')
    with caplog.at_level("WARNING", logger="vezina.config"):
        cfg = load_config(p, env={})
    assert cfg.roles.news == "News"
    assert "women_in_hockey" in caplog.text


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
        ("[games]\nunderdog_max_chance = 0.5\n", "underdog_max_chance: above 0 and under 0.5"),
        ("[games]\nunderdog_max_chance = 0\n", "underdog_max_chance: above 0 and under 0.5"),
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


def test_odds_and_parlays_sections(tmp_path):
    from vezina.odds.cache import cache_path

    defaults = load_config(tmp_path / "none.toml", env={"VEZINA_DB_PATH": "/app/var/v.sqlite3"})
    assert defaults.odds.cache_path == ""
    # the cache follows the database onto its volume
    assert cache_path(defaults) == "/app/var/odds.sqlite3"
    parlays = defaults.parlays
    assert (parlays.max_legs, parlays.max_open, parlays.max_stake, parlays.max_payout) == (
        10,
        10,
        0,
        0,
    )
    p = tmp_path / "c.toml"
    p.write_text('[odds]\ncache_path = "/data/o.sqlite3"\n[parlays]\nmax_stake = 500\n')
    cfg = load_config(p, env={})
    assert (cfg.odds.cache_path, cfg.parlays.max_stake) == ("/data/o.sqlite3", 500)
    for key in ("max_open", "bet_max_age_minutes", "void_after_hours"):
        p.write_text(f"[parlays]\n{key} = 0\n")
        with pytest.raises(ValueError, match=f"{key}: must be greater than 0"):
            load_config(p, env={})
    for legs in (0, MAX_LEGS + 1):
        p.write_text(f"[parlays]\nmax_legs = {legs}\n")
        with pytest.raises(ValueError, match=f"max_legs: must be from 1 to {MAX_LEGS}"):
            load_config(p, env={})
    p.write_text("[parlays]\nmax_payout = -1\n")
    with pytest.raises(ValueError, match="max_payout: must be 0 or more"):
        load_config(p, env={})


def test_same_game_factor_is_above_0_at_most_1_in_thousandths(tmp_path):
    assert load_config(tmp_path / "none.toml", env={}).parlays.same_game_factor == 0.85
    p = tmp_path / "c.toml"
    for value, factor in (("1", 1), ("0.5", 0.5), ("0.875", 0.875), ("0.001", 0.001)):
        p.write_text(f"[parlays]\nsame_game_factor = {value}\n")
        assert load_config(p, env={}).parlays.same_game_factor == factor
    for value, message in (
        ("0", "same_game_factor: must be greater than 0"),
        ("-0.5", "same_game_factor: must be greater than 0"),
        ("1.5", "same_game_factor: above 0 and at most 1, in thousandths"),
        ("0.8555", "same_game_factor: above 0 and at most 1, in thousandths"),
        ("true", "same_game_factor: expected float, got bool"),
        ('"0.85"', "same_game_factor: expected float, got str"),
    ):
        p.write_text(f"[parlays]\nsame_game_factor = {value}\n")
        with pytest.raises(ValueError, match=message):
            load_config(p, env={})


def test_the_odds_api_key_only_comes_from_the_environment(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[odds]\napi_key = "in-the-file"\n')
    with pytest.raises(ValueError, match=r"\[odds\] api_key: put it in .env as ODDS_API_KEY"):
        load_config(p, env={"ODDS_API_KEY": "k"})


def test_odds_source_settings(tmp_path):
    odds = load_config(tmp_path / "none.toml", env={}).odds
    assert (odds.provider, odds.fallback, odds.nhl_country, odds.api_key) == ("nhl", "", "US", "")
    assert odds.bookmakers == ("draftkings", "fanduel")
    assert (odds.requests_per_month, odds.reserve, odds.min_refresh_minutes) == (500, 100, 15)
    assert odds.refresh_minutes_before_first == (600, 120, 30)
    assert odds.refresh_minutes_before_wave == (30,)
    p = tmp_path / "c.toml"
    p.write_text(
        '[odds]\nprovider = "the-odds-api"\nbookmakers = [" FanDuel "]\n'
        'nhl_country = "ca"\nrefresh_minutes_before_first = [30, 600, 30]\n'
    )
    odds = load_config(p, env={"ODDS_API_KEY": " env-key "}).odds
    assert (odds.provider, odds.api_key, odds.bookmakers) == (
        "the-odds-api",
        "env-key",
        ("fanduel",),
    )
    assert odds.nhl_country == "CA" and odds.refresh_minutes_before_first == (600, 30)
    assert "env-key" not in repr(odds)  # the key stays out of logs
    assert load_config(p, env={}).odds.api_key == ""
    for bad, message in [
        ('provider = "pinnacle"', "provider: one of nhl, the-odds-api"),
        ('fallback = "nhl"', "fallback"),
        ('provider = "the-odds-api"\nfallback = "the-odds-api"', "fallback"),
        ('nhl_country = "USA"', "nhl_country"),
        (f"bookmakers = {[f'b{n}' for n in range(11)]}", "up to 10"),
        ('bookmakers = [""]', "bookmakers"),
        ("reserve = 500", "reserve: must be less than requests_per_month"),
        ("requests_per_month = 0", "requests_per_month: must be greater than 0"),
        ("min_refresh_minutes = 0", "min_refresh_minutes: must be greater than 0"),
        ("refresh_minutes_before_wave = [0]", "whole minutes from 1 to 1440"),
        ("refresh_minutes_before_first = [1441]", "whole minutes from 1 to 1440"),
    ]:
        p.write_text(f"[odds]\n{bad}\n")
        with pytest.raises(ValueError, match=message):
            load_config(p, env={})
    p.write_text("[parlays]\ndm_results = false\n")
    assert load_config(p, env={}).parlays.dm_results is False


def test_props_credits_per_day_covers_one_props_call(tmp_path):
    """A call costs up to a credit per prop market: a smaller daily allowance
    would refuse every /props, forever."""
    p = tmp_path / "c.toml"
    p.write_text("[odds]\nprops_credits_per_day = 4\n")  # the 5 default markets
    with pytest.raises(ValueError, match=r"props_credits_per_day: at least one per prop market"):
        load_config(p, env={})
    p.write_text('[odds]\nprops_credits_per_day = 1\nprop_markets = ["player_points"]\n')
    assert load_config(p, env={}).odds.props_credits_per_day == 1


def test_odds_cache_on_the_main_database_fails_at_load(tmp_path):
    p = tmp_path / "c.toml"
    db = str(tmp_path / "vezina.sqlite3")
    p.write_text(f'[bot]\ndb_path = "{db}"\n[odds]\ncache_path = "{db}"\n')
    with pytest.raises(ValueError, match="can't be the main database"):
        load_config(p, env={})


def test_bad_guild_id_env_fails_clearly(tmp_path):
    with pytest.raises(ValueError, match="VEZINA_GUILD_ID"):
        load_config(tmp_path / "none.toml", env={"VEZINA_GUILD_ID": "my-server"})
    assert load_config(tmp_path / "none.toml", env={"VEZINA_GUILD_ID": " 42 "}).bot.guild_id == 42


def test_exile_user_ids(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[exile]\nuser_ids = [123, 456]\n")
    assert load_config(p, env={}).exile.user_ids == (123, 456)
    p.write_text('[exile]\nuser_ids = ["123"]\n')
    with pytest.raises(
        ValueError, match=r"^\[exile\] user_ids: expected user IDs \(numbers\), got '123'$"
    ):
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
        ("moderator_ids = [0]", r"^\[roles\] moderator_ids: expected role IDs \(numbers\), got 0$"),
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


def test_praise_section(tmp_path):
    praise = load_config(tmp_path / "none.toml", env={}).praise
    assert (praise.enabled, praise.aliases) == (True, ())
    assert (praise.praise_emoji, praise.insult_emoji) == ("❤️", "😢")
    assert (praise.log_cooldown_minutes, praise.context_messages) == (10, 5)
    p = tmp_path / "c.toml"
    p.write_text(
        "[praise]\nenabled = false\n"
        'aliases = [" vez ", "V3z", "Vezzy Bot", "Véz"]\n'
        'praise_emoji = "<:hug:123456789012345678>"\ninsult_emoji = "💔"\n'
        f"log_cooldown_minutes = 0\ncontext_messages = {MAX_PRAISE_CONTEXT}\n"
    )
    praise = load_config(p, env={}).praise
    assert praise.enabled is False
    assert praise.aliases == ("vez", "V3z", "Vezzy Bot", "Véz")
    assert (praise.praise_emoji, praise.insult_emoji) == ("<:hug:123456789012345678>", "💔")
    assert (praise.log_cooldown_minutes, praise.context_messages) == (0, MAX_PRAISE_CONTEXT)


@pytest.mark.parametrize(
    "emoji",
    ["❤️", "😢", "🇨🇦", "👍🏽", "1\ufe0f\u20e3", "\u203c\ufe0f", "<a:dance:123456789012345678>"],
)
def test_praise_emojis_discord_takes(tmp_path, emoji):
    p = tmp_path / "c.toml"
    p.write_text(f'[praise]\npraise_emoji = "{emoji}"\n')
    assert load_config(p, env={}).praise.praise_emoji == emoji


@pytest.mark.parametrize(
    ("toml", "match"),
    [
        ('[praise]\nenabled = "yes"\n', "enabled: expected bool"),
        ('[praise]\naliases = "vez"\n', "aliases: expected array"),
        # "ty" would be thanks, "V" a letter; the word lists read no Cyrillic
        ('[praise]\naliases = ["ty"]\n', "aliases: names of 3 or more Latin letters or digits"),
        ('[praise]\naliases = ["V"]\n', "aliases: names of 3 or more"),
        ("[praise]\naliases = [5]\n", "aliases: names of 3 or more"),
        # "Vezina" in Cyrillic
        ('[praise]\naliases = ["\u0412\u0435\u0437\u0438\u043d\u0430"]\n', "aliases: names of 3"),
        # Discord takes no ":heart:" shortcode, no digits or plain arrow
        ('[praise]\npraise_emoji = ":heart:"\n', r"praise_emoji: an emoji like"),
        ('[praise]\npraise_emoji = "123"\n', r"praise_emoji: an emoji like"),
        ('[praise]\npraise_emoji = "\u2192"\n', r"praise_emoji: an emoji like"),
        ('[praise]\ninsult_emoji = "sad"\n', "insult_emoji: an emoji like"),
        ('[praise]\npraise_emoji = ""\n', "praise_emoji: an emoji like"),
        ('[praise]\npraise_emoji = "❤️ 😢"\n', "praise_emoji: an emoji like"),
        ('[praise]\ninsult_emoji = "<:sad:12>"\n', "insult_emoji: an emoji like"),
        ("[praise]\ncontext_messages = 11\n", "context_messages: must be from 0 to 10"),
        ("[praise]\ncontext_messages = -1\n", "context_messages: must be from 0 to 10"),
        ("[praise]\nlog_cooldown_minutes = -1\n", "log_cooldown_minutes: must be 0 or more"),
    ],
)
def test_bad_praise_settings_fail_at_load(tmp_path, toml, match):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ValueError, match=match):
        load_config(p, env={})


WEB_ON = (
    '[parlays]\nenabled = true\n[web]\nenabled = true\npublic_url = "https://bets.example.com"\n'
)


def test_web_off_by_default_and_listening_locally(tmp_path):
    web = load_config(tmp_path / "none.toml", env={}).web
    assert (web.enabled, web.host, web.port, web.public_url, web.link_hours) == (
        False,
        "127.0.0.1",
        8080,
        "",
        24,
    )
    p = tmp_path / "c.toml"
    p.write_text(WEB_ON + 'host = "0.0.0.0"\nport = 8443\nlink_hours = 168\n')
    web = load_config(p, env={}).web
    assert (web.enabled, web.host, web.port, web.public_url, web.link_hours) == (
        True,
        "0.0.0.0",
        8443,
        "https://bets.example.com",
        168,
    )


def test_web_host_env_overrides_the_file(tmp_path):
    # compose.yaml sets VEZINA_WEB_HOST=0.0.0.0: inside the container the page
    # must listen on the container's interface, whatever config.toml says
    p = tmp_path / "c.toml"
    p.write_text(WEB_ON)
    assert load_config(p, env={"VEZINA_WEB_HOST": " 0.0.0.0 "}).web.host == "0.0.0.0"
    assert load_config(p, env={"VEZINA_WEB_HOST": ""}).web.host == "127.0.0.1"


def test_web_needs_betting_on(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[web]\nenabled = true\npublic_url = "https://bets.example.com"\n')
    with pytest.raises(ValueError, match=r"\[web\] enabled: .*\[parlays\] enabled = true"):
        load_config(p, env={})


@pytest.mark.parametrize(
    "url",
    ["https://bets.example.com", "http://localhost:8080"],
)
def test_web_public_urls_taken(tmp_path, url):
    p = tmp_path / "c.toml"
    p.write_text(f'[parlays]\nenabled = true\n[web]\nenabled = true\npublic_url = "{url}"\n')
    assert load_config(p, env={}).web.public_url == url


@pytest.mark.parametrize(
    ("toml", "match"),
    [
        (WEB_ON.replace('public_url = "https://bets.example.com"\n', ""), "public_url: required"),
        ('[web]\npublic_url = "https://bets.example.com/"\n', "public_url: an http"),
        # the page loads /static/... from the host's root: a path would leave it blank
        ('[web]\npublic_url = "https://example.com/bets"\n', "public_url: an http"),
        ('[web]\npublic_url = "bets.example.com"\n', "public_url: an http"),
        ('[web]\npublic_url = "ftp://bets.example.com"\n', "public_url: an http"),
        ('[web]\npublic_url = "https://"\n', "public_url: an http"),
        ('[web]\npublic_url = "https://bets.example.com?x=1"\n', "public_url: an http"),
        ('[web]\npublic_url = "https://bets.example.com#x"\n', "public_url: an http"),
        ('[web]\npublic_url = "https://user@bets.example.com"\n', "public_url: an http"),
        ('[web]\npublic_url = "https://bets.example.com x"\n', "public_url: an http"),
        ('[web]\nhost = ""\n', "host: an address"),
        ('[web]\nhost = "127.0.0.1 x"\n', "host: an address"),
        ("[web]\nport = 0\n", "port: must be from 1 to 65535"),
        ("[web]\nport = 65536\n", "port: must be from 1 to 65535"),
        ('[web]\nport = "8080"\n', "port: expected int"),
        ("[web]\nlink_hours = 0\n", "link_hours: must be from 1 to 168"),
        ("[web]\nlink_hours = 169\n", "link_hours: must be from 1 to 168"),
        ("[web]\ntypo = 1\n", r"unknown config keys in \[web\]"),
    ],
)
def test_bad_web_settings_fail_at_load(tmp_path, toml, match):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ValueError, match=match):
        load_config(p, env={})


def test_server_name_and_invite_link_from_config_or_the_environment(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[bot]\nserver_name = "From config"\ninvite_link = "https://x/1"\n')
    bare = load_config(tmp_path / "none.toml", env={}).bot
    assert (bare.server_name, bare.invite_link) == ("", "")
    bot = load_config(p, env={}).bot
    assert (bot.server_name, bot.invite_link) == ("From config", "https://x/1")
    link = "https://discord.gg/UWJE4Jwa6t"
    env = {"SERVER_NAME": " Hockey Freaks ", "INVITE_LINK": f" {link} "}
    bot = load_config(p, env=env).bot
    assert (bot.server_name, bot.invite_link) == ("Hockey Freaks", link)
    blank = load_config(p, env={"SERVER_NAME": "  ", "INVITE_LINK": ""}).bot
    assert (blank.server_name, blank.invite_link) == ("From config", "https://x/1")
    with pytest.raises(ValueError, match="invite_link / INVITE_LINK: at most 200"):
        load_config(p, env={"INVITE_LINK": "x" * 201})
    with pytest.raises(ValueError, match="server_name / SERVER_NAME: at most 100"):
        load_config(p, env={"SERVER_NAME": "x" * 101})


def test_summary_max_wait_must_be_positive(tmp_path):
    p = tmp_path / "c.toml"
    assert load_config(tmp_path / "none.toml", env={}).games.summary_max_wait_minutes == 180
    p.write_text("[games]\nsummary_max_wait_minutes = 0\n")
    with pytest.raises(ValueError, match="summary_max_wait_minutes: more than 0"):
        load_config(p, env={})
