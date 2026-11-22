from datetime import datetime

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


def test_utcnow_is_aware():
    assert datetime.fromisoformat(utcnow()).tzinfo is not None


async def test_out_of_order_migration_applied(db, monkeypatch):
    import vezina.db as dbmod

    real = dbmod._migrations()
    late = (0, "CREATE TABLE late_one (x INTEGER);")
    monkeypatch.setattr(dbmod, "_migrations", lambda: sorted([*real, late]))
    await db.migrate()
    assert await db.fetchone("SELECT name FROM sqlite_master WHERE name = 'late_one'")
