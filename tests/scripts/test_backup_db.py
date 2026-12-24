import importlib.util
import shutil
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vezina.db import Database

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_db.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("backup_db", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(path: Path) -> dict[str, str]:
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute("SELECT key, value FROM kv").fetchall())
    finally:
        conn.close()


async def test_backup_of_the_running_bots_database_has_every_commit(tmp_path):
    """While the bot runs, its latest commits sit in the write-ahead log, not yet
    in vezina.sqlite3: a plain copy misses them, the backup has them, and a
    write still under way doesn't hold the backup up or end up in it."""
    script = _load_script()
    live = tmp_path / "var" / "vezina.sqlite3"
    live.parent.mkdir()
    db = await Database.open(str(live))
    try:
        await db.kv_set("age:1", "adult")
        writer = sqlite3.connect(live)  # another writer, mid-transaction
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO kv (key, value) VALUES ('half', 'done')")
        try:
            target = script.backup(live, tmp_path / "var" / "backup")
        finally:
            writer.rollback()
            writer.close()
        assert (tmp_path / "var" / "vezina.sqlite3-wal").exists()  # the bot still runs
        plain = shutil.copy(live, tmp_path / "plain.sqlite3")
    finally:
        await db.close()

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        _rows(plain)  # what `cp` gets: the commits still in vezina.sqlite3-wal are missing

    rows = _rows(target)
    assert rows["age:1"] == "adult"
    assert "half" not in rows
    assert target.parent == tmp_path / "var" / "backup"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    conn = sqlite3.connect(target)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert sorted(p.name for p in target.parent.iterdir()) == [target.name]  # no .part left


def test_prune_keeps_the_newest_backups_and_nothing_else_is_touched(tmp_path):
    script = _load_script()
    live = tmp_path / "vezina.sqlite3"
    sqlite3.connect(live).close()
    dest = tmp_path / "backup"
    made = [
        script.backup(live, dest, datetime(2026, 12, day, 4, 17, tzinfo=UTC)) for day in (1, 2, 3)
    ]
    other = dest / "vezina-keep-me.sqlite3"
    other.write_text("")
    assert script.prune(dest, "vezina", 2) == [made[0]]
    assert sorted(dest.iterdir()) == sorted([*made[1:], other])
    assert script.prune(dest, "vezina", 0) == []  # 0 keeps every one


def test_main_writes_a_backup_and_reports_a_missing_database(tmp_path, capsys):
    script = _load_script()
    live = tmp_path / "vezina.sqlite3"
    assert script.main(["--db", str(live), "--dest", str(tmp_path / "b")]) == 1
    assert "no database" in capsys.readouterr().err
    sqlite3.connect(live).close()
    assert script.main(["--db", str(live), "--dest", str(tmp_path / "b")]) == 0
    written = Path(capsys.readouterr().out.splitlines()[0])
    assert written.parent == tmp_path / "b" and written.is_file()
