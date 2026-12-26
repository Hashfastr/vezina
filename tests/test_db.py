import asyncio
from datetime import datetime

import pytest

from vezina.db import Database, _migrations, utcnow


async def test_migrate_is_idempotent(db):
    assert await db.migrate() == _migrations()[-1][0]
    tables = {r["name"] for r in await db.fetchall("SELECT name FROM sqlite_master")}
    assert {"games", "user_profile", "feeds", "team_gifs", "kv"} <= tables


async def test_execute_and_fetch(db):
    rid = await db.execute(
        "INSERT INTO mod_reports (user_id, severity, reason, created_at) VALUES (?,?,?,?)",
        (1, "low", "test", utcnow()),
    )
    row = await db.fetchone("SELECT * FROM mod_reports WHERE id = ?", (rid,))
    assert row["reason"] == "test" and row["status"] == "open"
    assert len(await db.fetchall("SELECT * FROM mod_reports")) == 1


async def test_fetchone_missing(db):
    assert await db.fetchone("SELECT * FROM games WHERE game_id = 1") is None


async def test_kv(db):
    assert await db.kv_get("x") is None
    await db.kv_set("x", "1")
    await db.kv_set("x", "2")
    assert await db.kv_get("x") == "2"


async def test_foreign_keys_enforced(db):
    fid = await db.execute("INSERT INTO feeds (url, channel_id) VALUES ('u', 1)")
    await db.execute("INSERT INTO feed_seen VALUES (?, 'e')", (fid,))
    await db.execute("DELETE FROM feeds WHERE id = ?", (fid,))
    assert await db.fetchall("SELECT * FROM feed_seen") == []


async def test_open_file(tmp_path):
    d = await Database.open(str(tmp_path / "x.sqlite3"))
    await d.kv_set("a", "b")
    await d.close()
    d = await Database.open(str(tmp_path / "x.sqlite3"))
    assert await d.kv_get("a") == "b"
    await d.close()


async def test_open_applies_the_given_migrations_package(tmp_path):
    """The odds cache opens with its own migrations; the main database keeps
    vezina.migrations (the default)."""
    d = await Database.open(str(tmp_path / "o.sqlite3"), "vezina.odds.migrations")
    try:
        names = {r["name"] for r in await d.fetchall("SELECT name FROM sqlite_master")}
        assert "odds_fetches" in names and "kv" not in names
        assert d.migrations == "vezina.odds.migrations"
        assert await d.migrate() == 1  # its own package again, not the main one
    finally:
        await d.close()


async def test_open_uses_the_write_ahead_log(tmp_path):
    """WAL: a commit appends to vezina.sqlite3-wal (no page rewrite behind a
    rollback journal), and readers such as scripts/backup_db.py never block it."""
    path = tmp_path / "x.sqlite3"
    d = await Database.open(str(path))
    try:
        await d.kv_set("a", "b")
        [[mode]] = await d.fetchall("PRAGMA journal_mode")
        [[sync]] = await d.fetchall("PRAGMA synchronous")
        assert (mode, sync) == ("wal", 1)  # 1: NORMAL
        assert (tmp_path / "x.sqlite3-wal").exists()
    finally:
        await d.close()
    assert not (tmp_path / "x.sqlite3-wal").exists()  # a clean close folds it back in


@pytest.mark.parametrize(
    ("sql", "index"),
    [
        (
            "SELECT * FROM gif_proposals WHERE approval_message_id = ?",
            "gif_proposals_approval_message",
        ),
        (
            "SELECT * FROM gender_requests WHERE message_id = ? AND status = ?",
            "gender_requests_message",
        ),
        ("SELECT * FROM nominations WHERE message_id = ? AND status = ?", "nominations_message"),
        ("DELETE FROM link_check_posts WHERE author_id = ?", "link_check_posts_author"),
    ],
)
async def test_lookups_on_every_reaction_or_delete_use_an_index(db, sql, index):
    params = (1,) * sql.count("?")
    plan = await db.fetchall(f"EXPLAIN QUERY PLAN {sql}", params)
    assert any(index in row["detail"] for row in plan), [row["detail"] for row in plan]


def test_utcnow_is_aware():
    assert datetime.fromisoformat(utcnow()).tzinfo is not None


async def test_out_of_order_migration_applied(db, monkeypatch):
    import vezina.db as dbmod

    real = dbmod._migrations()
    late = (0, "CREATE TABLE late_one (x INTEGER);")
    monkeypatch.setattr(dbmod, "_migrations", lambda files=None: sorted([*real, late]))
    await db.migrate()
    assert await db.fetchone("SELECT name FROM sqlite_master WHERE name = 'late_one'")


async def test_failed_migration_leaves_nothing_and_retries(db, monkeypatch):
    import sqlite3

    import pytest

    import vezina.db as dbmod

    real = dbmod._migrations()
    broken = (900, "ALTER TABLE kv ADD COLUMN extra TEXT;\nALTER TABLE nope ADD COLUMN x TEXT;")
    monkeypatch.setattr(dbmod, "_migrations", lambda files=None: [*real, broken])
    with pytest.raises(sqlite3.OperationalError):
        await db.migrate()
    columns = {r["name"] for r in await db.fetchall("PRAGMA table_info(kv)")}
    assert "extra" not in columns  # the first ALTER was rolled back
    assert not await db.fetchone("SELECT 1 FROM schema_version WHERE version = 900")

    fixed = (900, "ALTER TABLE kv ADD COLUMN extra TEXT;")
    monkeypatch.setattr(dbmod, "_migrations", lambda files=None: [*real, fixed])
    assert await db.migrate() == 900
    columns = {r["name"] for r in await db.fetchall("PRAGMA table_info(kv)")}
    assert "extra" in columns
    await db.kv_set("still", "works")


async def test_schema_version_unique(db):
    import sqlite3

    import pytest

    with pytest.raises(sqlite3.IntegrityError):
        await db.execute("INSERT INTO schema_version VALUES (1)")


async def test_transaction_commits(db):
    async with db.transaction():
        await db.kv_set("a", "1")
        await db.kv_set("b", "2")
        assert await db.kv_get("a") == "1"  # same task: no wait, no deadlock
    assert await db.kv_get("b") == "2"
    assert not db.conn.in_transaction


async def test_transaction_rolls_back_on_failure(db):
    await db.kv_set("a", "0")
    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.kv_set("a", "1")
            async with db.transaction():  # nested: joins the outer one
                await db.kv_set("b", "2")
            raise RuntimeError
    assert await db.kv_get("a") == "0"
    assert await db.kv_get("b") is None
    async with db.transaction():  # usable again after a rollback
        await db.kv_set("c", "3")
    assert await db.kv_get("c") == "3"


async def test_other_tasks_wait_for_the_transaction(db):
    """Another task's execute must not commit (or read) a half-done transaction."""
    inside = asyncio.Event()
    release = asyncio.Event()

    async def tx():
        async with db.transaction():
            await db.kv_set("a", "1")
            inside.set()
            await release.wait()
            raise RuntimeError

    task = asyncio.create_task(tx())
    await inside.wait()
    other = asyncio.create_task(db.kv_set("b", "2"))
    reader = asyncio.create_task(db.kv_get("a"))
    await asyncio.sleep(0.05)
    assert not other.done() and not reader.done()
    release.set()
    with pytest.raises(RuntimeError):
        await task
    await other
    assert await reader is None  # never saw the rolled-back write
    assert await db.kv_get("a") is None
    assert await db.kv_get("b") == "2"


async def test_transaction_rolls_back_on_cancel(db):
    inside = asyncio.Event()

    async def tx():
        async with db.transaction():
            await db.kv_set("a", "1")
            inside.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(tx())
    await inside.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await db.kv_get("a") is None


async def test_executemany(db):
    await db.executemany("INSERT INTO kv (key, value) VALUES (?, ?)", [("a", "1"), ("b", "2")])
    assert [r["key"] for r in await db.fetchall("SELECT key FROM kv ORDER BY key")] == ["a", "b"]


async def test_030_prunes_live_posts_and_topics_of_archived_games(db):
    for game_id, state in ((1, "archived"), (2, "live")):
        await db.execute(
            "INSERT INTO games (game_id, away, home, start_utc, state) "
            "VALUES (?, 'A', 'B', 'x', ?)",
            (game_id, state),
        )
        await db.execute(
            "INSERT INTO live_posts (game_id, fingerprint, message_id, signature) "
            "VALUES (?, 'f', 5, 's')",
            (game_id,),
        )
        await db.kv_set(f"topic:{game_id}", "{}")
    await db.kv_set("other", "kept")
    await db.execute("DELETE FROM schema_version WHERE version = 30")
    await db.migrate()  # re-applies 030 only
    rows = await db.fetchall("SELECT game_id FROM live_posts")
    assert [r["game_id"] for r in rows] == [2]
    assert await db.kv_get("topic:1") is None
    assert await db.kv_get("topic:2") == "{}"
    assert await db.kv_get("other") == "kept"


async def test_056_drops_legacy_channels(db):
    tables = {r["name"] for r in await db.fetchall("SELECT name FROM sqlite_master")}
    assert "cutover_map" in tables and "legacy_channels" not in tables


def test_duplicate_migration_versions_raise(tmp_path):
    (tmp_path / "001_init.sql").write_text("SELECT 1;")
    (tmp_path / "002_a.sql").write_text("SELECT 2;")
    assert [v for v, _ in _migrations(tmp_path)] == [1, 2]
    (tmp_path / "002_b.sql").write_text("SELECT 3;")
    with pytest.raises(RuntimeError, match="duplicate migration version 2"):
        _migrations(tmp_path)


def test_shipped_migrations_have_unique_versions():
    versions = [v for v, _ in _migrations()]
    assert len(versions) == len(set(versions)) and versions == sorted(versions)


async def test_failed_migration_on_open_closes_the_connection(tmp_path, monkeypatch):
    """aiosqlite's worker thread is not a daemon: a connection left open after a
    failed migration would keep the process alive instead of letting it exit."""
    import sqlite3

    import aiosqlite

    import vezina.db as dbmod

    opened: list[aiosqlite.Connection] = []
    real_connect = aiosqlite.connect

    def connect(path):
        conn = real_connect(path)
        opened.append(conn)
        return conn

    monkeypatch.setattr(dbmod.aiosqlite, "connect", connect)
    broken = [(1, "ALTER TABLE nope ADD COLUMN x;")]
    monkeypatch.setattr(dbmod, "_migrations", lambda files=None: broken)
    with pytest.raises(sqlite3.OperationalError):
        await Database.open(str(tmp_path / "x.sqlite3"))
    [conn] = opened
    conn._thread.join(timeout=5)
    assert not conn._thread.is_alive()


def test_shipped_migrations_leave_transactions_to_the_runner():
    """migrate() wraps each file in BEGIN/COMMIT with its version row; a file
    committing on its own would break that, and PRAGMA foreign_keys is a no-op
    inside a transaction."""
    import re

    pattern = re.compile(r"^\s*(BEGIN|COMMIT|END|ROLLBACK|PRAGMA)\b", re.I | re.M)
    offenders = [v for v, sql in _migrations() if pattern.search(sql)]
    assert offenders == []
