"""Online, verified backup of the SQLite database, taken before every migration.

``python -m job_hunter.db_backup`` copies the configured database with SQLite's online backup
API (consistent even while the API is running), checks the copy with ``PRAGMA integrity_check``
and compares every table's row count with the source, then prints the backup's path. It exits
non-zero when anything is wrong, so ``scripts/container-entrypoint.sh`` never migrates without a
good backup. Backups are written under ``PRIVATE_DATA_DIR/backups`` with mode 0600; they hold the
candidate's private data and must never be committed or shared.

Restoring is deliberately manual (docs/DEPLOYMENT.md, "Restoring a backup"):

* stop n8n, the dashboard and the API;
* copy the backup over the database file;
* remove stale ``-wal``/``-shm`` files;
* upgrade the restored database with the code you run.

Never start older code to match an old backup. Code before 08fc5e6 has no API authentication.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from job_hunter.config import get_settings


class BackupError(RuntimeError):
    """The backup could not be taken or did not verify; nothing may be migrated."""


def sqlite_path(url: str) -> Path:
    prefix = "sqlite:///"
    if not url.startswith(prefix) or url.endswith(":memory:"):
        raise BackupError("Only a file-based SQLite database can be backed up with this tool.")
    return Path(url[len(prefix):].split("?", 1)[0])


def _tables(connection: sqlite3.Connection) -> list[str]:
    return [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]


def _counts(connection: sqlite3.Connection) -> dict[str, int]:
    return {table: int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            for table in _tables(connection)}


def _revision(connection: sqlite3.Connection) -> str:
    if "alembic_version" not in _tables(connection):
        return "unmanaged"
    rows = [row[0] for row in connection.execute("SELECT version_num FROM alembic_version")]
    return "-".join(rows) or "none"


def backup_database(url: str | None = None, dest_dir: Path | None = None, *, now: datetime | None = None) -> Path | None:
    """Back up and verify the database. Returns the backup path, or None when there is no
    database file yet (first start: nothing to protect)."""
    settings = get_settings()
    source = sqlite_path(url or settings.database_url)
    if not source.exists():
        return None
    target_dir = Path(dest_dir or settings.private_data_dir / "backups")
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
    with sqlite3.connect(str(source), timeout=30) as src:
        revision = _revision(src)
        target = target_dir / f"job_hunter-{stamp}-{revision}.sqlite3"
        partial = target.with_suffix(".partial")
        if target.exists() or partial.exists():
            raise BackupError(f"{target} already exists; refusing to overwrite a backup.")
        dst = sqlite3.connect(str(partial))
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise BackupError(f"The backup failed its integrity check: {check}")
            expected, copied = _counts(src), _counts(dst)
            if expected != copied:
                raise BackupError("The backup's row counts differ from the database's.")
        finally:
            dst.close()
    os.chmod(partial, 0o600)
    partial.rename(target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m job_hunter.db_backup", description=__doc__.splitlines()[0])
    parser.add_argument("--dest", type=Path, default=None, help="Directory for the backup (default PRIVATE_DATA_DIR/backups).")
    args = parser.parse_args(argv)
    try:
        path = backup_database(dest_dir=args.dest)
    except (BackupError, sqlite3.Error, OSError) as exc:
        print(f"Backup failed; nothing will be migrated: {exc}", file=sys.stderr)
        return 1
    print("No database file yet; nothing to back up." if path is None else f"Verified backup: {path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
