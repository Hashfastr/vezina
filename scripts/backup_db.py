"""Back up Vezina's SQLite database, safely while the bot runs.

Usage (from the checkout): python3 scripts/backup_db.py [--db var/vezina.sqlite3]
    [--dest var/backup] [--keep 14]

Uses SQLite's online backup API through Python's own sqlite3 module (no
`sqlite3` command needed): the copy is a consistent snapshot that includes what
is still in the write-ahead log, where a plain `cp` of a database in use can be
torn or miss the latest commits. Writes <dest>/vezina-<UTC time>.sqlite3 (mode
600, <dest> mode 700) as one self-contained file, checks it (PRAGMA quick_check),
then deletes all but the newest --keep backups in <dest> (0 keeps every one).
The rest of the bot's state (modlog.jsonl, evidence/, data/team_gifs/, ...) is
listed in README "Backups". Scheduled: deploy/vezina-backup.timer, or cron.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# runs under the host's python3 too (podman installs), which may predate datetime.UTC
UTC = timezone.utc  # noqa: UP017


def backup(db: Path, dest: Path, now: datetime | None = None) -> Path:
    """Copy the database at `db` into `dest`; returns the backup's path. The
    copy is written as `<name>.part` and renamed once checked, so a backup in
    `dest` is never a half-written one."""
    if not db.is_file():
        raise FileNotFoundError(f"no database at {db}")
    now = now or datetime.now(UTC)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = dest / f"{db.stem}-{now:%Y%m%d-%H%M%S}.sqlite3"
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)
    os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # owner-only
    try:
        # read-only: the backup never writes the live database
        source = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            copy = sqlite3.connect(part)
            try:
                source.backup(copy)
                copy.execute("PRAGMA journal_mode = DELETE")  # no -wal beside the copy
                check = copy.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                copy.close()
        finally:
            source.close()
        if check != "ok":
            raise RuntimeError(f"the copy of {db} failed its check: {check}")
        part.replace(target)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return target


def prune(dest: Path, stem: str, keep: int) -> list[Path]:
    """Delete all but the newest `keep` backups of `stem` in `dest` (0: none
    deleted); returns the deleted ones. Only names this script writes count."""
    if keep <= 0:
        return []
    name = re.compile(rf"{re.escape(stem)}-\d{{8}}-\d{{6}}\.sqlite3")
    backups = sorted(p for p in dest.iterdir() if name.fullmatch(p.name))  # oldest first
    doomed = backups[:-keep]
    for path in doomed:
        path.unlink()
    return doomed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up Vezina's database while it runs.")
    parser.add_argument("--db", type=Path, default=Path("var/vezina.sqlite3"))
    parser.add_argument("--dest", type=Path, default=Path("var/backup"))
    parser.add_argument(
        "--keep", type=int, default=14, help="newest backups kept in --dest (0 = all)"
    )
    args = parser.parse_args(argv)
    try:
        target = backup(args.db, args.dest)
        deleted = prune(args.dest, args.db.stem, args.keep)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        print(f"backup_db: {exc}", file=sys.stderr)
        return 1
    print(target)
    for path in deleted:
        print(f"deleted {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
