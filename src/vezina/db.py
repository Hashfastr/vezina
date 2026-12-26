"""Thin async SQLite wrapper with numbered SQL migrations.

Feature modules write their own SQL against this; keeping queries next to the
feature that owns them makes each feature auditable on its own.

The one aiosqlite connection is shared by every task. Each `execute` commits,
so a multi-statement write must run inside `async with db.transaction():` —
otherwise another task's `execute` could commit it half done. Every method
here waits while another task holds a transaction; inside its own transaction
a task calls the same methods, which then neither wait nor commit.

The database runs in WAL mode: a commit appends to `<db>-wal` instead of
rewriting pages behind a rollback journal (a commit per call stays cheap), and
readers (an operator's `sqlite3` session, scripts/backup_db.py) never block the
bot's writes. Its `-wal` and `-shm` files sit beside the database: copy
`vezina.sqlite3*` together, and only while the bot is stopped.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import aiosqlite

Row = aiosqlite.Row

# the main database's migrations; the odds cache has its own (vezina.odds.migrations)
MAIN_MIGRATIONS = "vezina.migrations"


def utcnow() -> str:
    """Current UTC time as an ISO-8601 string (the DB timestamp format)."""
    return datetime.now(UTC).isoformat()


def _migrations(files: Any = None) -> list[tuple[int, str]]:
    """(version, sql) for each migration file, in order. Two files sharing a
    version number would make the second one silently skipped, so it raises."""
    files = files if files is not None else resources.files(MAIN_MIGRATIONS)
    out: dict[int, tuple[str, str]] = {}
    for f in files.iterdir():
        if f.name.endswith(".sql"):
            version = int(f.name.split("_", 1)[0])
            if version in out:
                raise RuntimeError(
                    f"duplicate migration version {version}: {out[version][0]} and {f.name}"
                )
            out[version] = (f.name, f.read_text())
    return [(v, sql) for v, (_, sql) in sorted(out.items())]


class Database:
    def __init__(self, conn: aiosqlite.Connection, migrations: str = MAIN_MIGRATIONS) -> None:
        self.conn = conn
        self.migrations = migrations  # the package of numbered .sql files `migrate` applies
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None  # task holding the transaction

    def _in_transaction(self) -> bool:
        return self._owner is not None and self._owner is asyncio.current_task()

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[bool]:
        """Wait for any other task's transaction; yields whether to commit
        (False when the calling task is itself inside a transaction)."""
        if self._in_transaction():
            yield False
            return
        async with self._lock:
            yield True

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Database]:
        """Run several statements atomically: COMMIT on success, ROLLBACK on any
        exception (cancellation included). Other tasks' calls wait until it ends;
        this task keeps using `execute`/`fetch*` (they don't commit inside).
        A nested `transaction()` in the same task joins the outer one."""
        if self._in_transaction():
            yield self
            return
        async with self._lock:
            if self.conn.in_transaction:
                # a statement run straight on `conn` and not yet committed: it
                # was meant to commit anyway, and BEGIN would fail on top of it
                await self.conn.commit()
            await self.conn.execute("BEGIN")
            self._owner = asyncio.current_task()
            try:
                yield self
            except BaseException:
                await self.conn.rollback()
                raise
            else:
                await self.conn.commit()
            finally:
                self._owner = None

    @classmethod
    async def open(cls, path: str, migrations: str = MAIN_MIGRATIONS) -> Database:
        """Open (creating) the database at `path` and apply the migrations of the
        package `migrations` (default: the main database's)."""
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        db = cls(conn, migrations)
        try:
            await conn.execute("PRAGMA foreign_keys = ON")
            # WAL is stored in the file (set once); NORMAL is safe with WAL: a
            # power loss may drop the last commits, never corrupt the database
            await conn.execute("PRAGMA journal_mode = WAL")
            await conn.execute("PRAGMA synchronous = NORMAL")
            await db.migrate()
        except BaseException:
            # aiosqlite's worker thread isn't a daemon: left open, it would keep
            # the process alive after a failed migration instead of exiting
            await conn.close()
            raise
        return db

    async def close(self) -> None:
        await self.conn.close()

    async def migrate(self, migrations: str | None = None) -> int:
        """Apply every migration not yet recorded; returns the highest version.
        `migrations` is the package of .sql files (default: the one it was opened with).

        Tracks each applied version (not just the max) so migrations merged out
        of numeric order are still applied. Each migration and its version row
        run in one transaction (SQLite DDL is transactional): a migration that
        fails part way leaves nothing behind and is retried on the next start.
        """
        await self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
        await self.conn.commit()
        applied = {r["version"] for r in await self.fetchall("SELECT version FROM schema_version")}
        for version, sql in _migrations(resources.files(migrations or self.migrations)):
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
        async with self._turn() as commit:
            cur = await self.conn.execute(sql, tuple(params))
            if commit:
                await self.conn.commit()
        return cur.lastrowid or 0

    async def execute_count(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write statement and commit. Returns the number of rows changed, so
        a conditional UPDATE/DELETE can tell whether it won (claim-once writes)."""
        async with self._turn() as commit:
            cur = await self.conn.execute(sql, tuple(params))
            if commit:
                await self.conn.commit()
        return cur.rowcount

    async def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]) -> None:
        """Run a write statement once per parameter tuple and commit."""
        async with self._turn() as commit:
            await self.conn.executemany(sql, [tuple(p) for p in seq_of_params])
            if commit:
                await self.conn.commit()

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> Row | None:
        # reads wait too: another task's uncommitted (maybe rolled back) rows
        # are visible on this shared connection
        async with self._turn(), self.conn.execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[Row]:
        async with self._turn(), self.conn.execute(sql, tuple(params)) as cur:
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
