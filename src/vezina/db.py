"""Thin async SQLite wrapper with numbered SQL migrations.

Feature modules write their own SQL against this; keeping queries next to the
feature that owns them makes each feature auditable on its own.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import aiosqlite

Row = aiosqlite.Row


def utcnow() -> str:
    """Current UTC time as an ISO-8601 string (the DB timestamp format)."""
    return datetime.now(UTC).isoformat()


def _migrations() -> list[tuple[int, str]]:
    files = resources.files("vezina.migrations")
    out = []
    for f in files.iterdir():
        if f.name.endswith(".sql"):
            out.append((int(f.name.split("_", 1)[0]), f.read_text()))
    return sorted(out)


class Database:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    @classmethod
    async def open(cls, path: str) -> Database:
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        db = cls(conn)
        await db.migrate()
        return db

    async def close(self) -> None:
        await self.conn.close()

    async def migrate(self) -> int:
        """Apply every migration not yet recorded; returns the highest version.

        Tracks each applied version (not just the max) so migrations merged out
        of numeric order are still applied. Each migration and its version row
        run in one transaction (SQLite DDL is transactional): a migration that
        fails part way leaves nothing behind and is retried on the next start.
        """
        await self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
        await self.conn.commit()
        applied = {r["version"] for r in await self.fetchall("SELECT version FROM schema_version")}
        for version, sql in _migrations():
            if version in applied:
                continue
            script = (
                f"BEGIN;\n{sql}\n;\nINSERT INTO schema_version VALUES ({int(version)});\nCOMMIT;"
            )
            try:
                await self.conn.executescript(script)
            except Exception:
                await self.conn.rollback()
                raise
            applied.add(version)
        return max(applied, default=0)

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write statement and commit. Returns lastrowid."""
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.lastrowid or 0

    async def execute_count(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write statement and commit. Returns the number of rows changed, so
        a conditional UPDATE/DELETE can tell whether it won (claim-once writes)."""
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.rowcount

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> Row | None:
        async with self.conn.execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[Row]:
        async with self.conn.execute(sql, tuple(params)) as cur:
            return list(await cur.fetchall())

    async def kv_get(self, key: str) -> str | None:
        row = await self.fetchone("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else None

    async def kv_delete(self, key: str) -> None:
        await self.execute("DELETE FROM kv WHERE key = ?", (key,))

    async def kv_set(self, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
