import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from vezina.config import BotConfig, Config, ModLogConfig, WebConfig
from vezina.modlog import record
from vezina.modlog.journal import Journal, encode, journal_path
from vezina.web import links


def test_path_defaults_next_to_the_database():
    cfg = Config(bot=BotConfig(db_path="/opt/vezina/var/vezina.sqlite3"))
    assert journal_path(cfg) == Path("/opt/vezina/var/modlog.jsonl")
    assert journal_path(Config(bot=BotConfig(db_path=":memory:"))) is None
    assert journal_path(Config(modlog=ModLogConfig(path="/x/log.jsonl"))) == Path("/x/log.jsonl")


def test_encode_is_one_json_line():
    when = datetime(2026, 1, 1, tzinfo=UTC)
    line = encode(
        "join", {"user_id": 1, "at": when, "ids": {3}, "obj": SimpleNamespace(id=7)}, when
    )
    assert "\n" not in line
    assert json.loads(line) == {
        "ts": when.isoformat(),
        "kind": "join",
        "user_id": 1,
        "at": when.isoformat(),
        "ids": [3],
        "obj": 7,
    }


def test_journal_appends(tmp_path):
    journal = Journal(tmp_path / "log.jsonl")
    journal.write("join", user_id=1)
    journal.write("leave", user_id=1, name="bøb")
    rows = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert [r["kind"] for r in rows] == ["join", "leave"]
    assert rows[1]["name"] == "bøb"


def test_journal_without_path_or_unwritable_does_not_raise(tmp_path):
    Journal(None).write("join")
    Journal(tmp_path / "missing-dir" / "log.jsonl").write("join")


def test_record_journals_and_queues(tmp_path):
    cog = MagicMock()
    bot = SimpleNamespace(journal=Journal(tmp_path / "j.jsonl"), get_cog=lambda name: cog)
    assert record(bot, "exile", "line", user_id=5) is True
    cog.queue.assert_called_once_with("line")
    row = json.loads((tmp_path / "j.jsonl").read_text())
    assert row["kind"] == "exile" and row["user_id"] == 5 and row["line"] == "line"


def test_record_without_the_cog_says_so():
    assert record(SimpleNamespace(), "x", "line") is False
    assert record(SimpleNamespace(get_cog=lambda name: None), "x", "line") is False
    assert record(SimpleNamespace(get_cog=lambda name: MagicMock()), "x") is False  # no line


def test_record_hides_bet_link_tokens_in_the_line_and_the_journal(tmp_path):
    """A flagged link carrying one, named (defanged) in #mod-log and the
    journal (vezina-gcm.1): its token hidden, the rest as written."""
    token = "AbC-_0123456789abcdefg"
    shown = f"evil[.]example/r?u=bets[.]example[.]com/{token}"
    hidden = shown.replace(token, links.TOKEN_MASK)
    cog = MagicMock()
    bot = SimpleNamespace(
        config=Config(web=WebConfig(public_url="https://bets.example.com")),
        journal=Journal(tmp_path / "j.jsonl"),
        get_cog=lambda name: cog,
    )
    record(bot, "given_up", f"gave up on `{shown}`", links=(shown,), by={"why": shown}, n=3)
    cog.queue.assert_called_once_with(f"gave up on `{hidden}`")
    row = json.loads((tmp_path / "j.jsonl").read_text())
    assert row["links"] == [hidden] and row["by"] == {"why": hidden} and row["n"] == 3
    assert token not in json.dumps(row)
