# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Back up the portal's database: ``python -m app.backup <directory>``.

``balances_daily`` is the one table no source can supply again, so this makes
a verified copy and only then retires old ones. It is a command for the
deployment to schedule once a day, never called by the web process. It is
safe while the portal runs: SQLite's online backup reads one consistent
snapshot and does not block the writer.

Each run writes ``portal-YYYYMMDD-HHMMSS.db`` (UTC), a single self-contained
file readable only by the user that made it. The copy gets its final name only
after it has been checked, so a file with that name is always a whole backup.

Exit status: 0 when the backup was made; 1 when it could not be made or
checked, or when a day of history that an earlier backup holds is missing from
it (the new copy is kept and nothing is deleted, so the older history stays);
2 when the command is not set up properly.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from app.db import copy_database

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = structlog.get_logger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_READY = 2

DEFAULT_KEEP = 30

_NAME = re.compile(r"portal-\d{8}-\d{6}\.db")
_PARTIAL_SUFFIX = ".partial"


class BackupError(Exception):
    """A backup could not be made or did not pass its checks."""


def _open_existing(path: Path) -> sqlite3.Connection:
    """Open a database without ever creating one.

    A plain ``connect`` on a mistyped path makes an empty file, which would
    then be backed up as if it were the real thing.

    Args:
        path (Path): Database file.

    Returns:
        sqlite3.Connection: Open connection.
    """
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)


def history_dates(path: Path) -> frozenset[str]:
    """Read which days of balance history a database file holds.

    Days are compared rather than rows, because a delivery may replace an
    account within its own day, which can lower the row count.

    Args:
        path (Path): Database or backup file.

    Returns:
        frozenset[str]: The different dates in ``balances_daily``.
    """
    with closing(_open_existing(path)) as conn:
        rows = conn.execute("SELECT DISTINCT date FROM balances_daily").fetchall()
    return frozenset(str(row[0]) for row in rows)


def existing_backups(directory: Path) -> list[Path]:
    """List finished backups, oldest first.

    Only names this command writes are listed, so any other file in the
    directory is never counted or deleted.

    Args:
        directory (Path): Backup directory.

    Returns:
        list[Path]: Backup files in date order.
    """
    return sorted(p for p in directory.iterdir() if _NAME.fullmatch(p.name))


def _days_that_must_survive(backups: list[Path]) -> set[str]:
    """Collect the days a new backup may not be missing.

    A day is final once a later one exists, so that is every day in every
    readable backup except that backup's own newest day, which a same-day
    delivery may still correct. Every kept backup counts, not only the latest:
    a copy that was refused must never become the measure for the next one.

    Args:
        backups (list[Path]): Finished backup files.

    Returns:
        set[str]: Dates the new copy has to contain.
    """
    needed: set[str] = set()
    for path in backups:
        try:
            dates = history_dates(path)
        except sqlite3.Error:
            logger.warning("backup_unreadable", file=path.name)
            continue
        needed |= dates - {max(dates, default="")}
    return needed


def _write_checked_copy(source: Path, target: Path) -> frozenset[str]:
    """Copy the database to ``target`` and check the copy.

    Args:
        source (Path): Live database file.
        target (Path): File to write; it must not exist yet.

    Returns:
        frozenset[str]: Days of balance history in the copy.

    Raises:
        BackupError: When the copy fails SQLite's integrity check.
    """
    with closing(_open_existing(source)) as conn:
        copy_database(conn, target)
    with closing(_open_existing(target)) as copy:
        result = [str(row[0]) for row in copy.execute("PRAGMA integrity_check")]
    if result != ["ok"]:
        msg = "integrity_check_failed"
        raise BackupError(msg)
    return history_dates(target)


def _free_name(directory: Path, moment: datetime) -> str:
    """Return the first unused backup name at or after ``moment``."""
    while True:
        name = f"portal-{moment.astimezone(timezone.utc):%Y%m%d-%H%M%S}.db"
        if not (directory / name).exists():
            return name
        moment += timedelta(seconds=1)


def back_up(source: Path, directory: Path, *, keep: int, now: datetime) -> bool:
    """Make one checked backup, then delete the oldest beyond ``keep``.

    #CRITICAL: data integrity: old backups are deleted only after the new one
    passed its checks and holds every final day the kept backups hold, so a
    damaged, emptied or recreated database can never push good history out.
    No finished backup is ever written over.
    #VERIFY: tests/unit/test_backup.py covers a shrunken, a recreated and a
    damaged source, and two runs in one second.

    Args:
        source (Path): Live database file.
        directory (Path): Existing directory to write to.
        keep (int): How many backups to keep, at least 1.
        now (datetime): Time used in the file name.

    Returns:
        bool: True when all is well, False when the new backup is missing days
        of history that an earlier one holds.
    """
    for leftover in directory.iterdir():
        if _NAME.fullmatch(leftover.name.removesuffix(_PARTIAL_SUFFIX)) and (
            leftover.name.endswith(_PARTIAL_SUFFIX)
        ):
            leftover.unlink()
    before = existing_backups(directory)
    name = _free_name(directory, now)
    partial = directory / f"{name}{_PARTIAL_SUFFIX}"
    try:
        dates = _write_checked_copy(source, partial)
        missing = _days_that_must_survive(before) - dates
        partial.replace(directory / name)
    finally:
        partial.unlink(missing_ok=True)
    if missing:
        logger.error(
            "backup_history_shrank",
            file=name,
            days=len(dates),
            missing_days=len(missing),
        )
        return False
    deleted = existing_backups(directory)[:-keep]
    for old in deleted:
        old.unlink()
    logger.info("backup_done", file=name, days=len(dates), deleted=len(deleted))
    return True


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.backup",
        description="Make a checked copy of the portal database at SQLITE_PATH.",
    )
    parser.add_argument("directory", type=Path, help="existing directory to write to")
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help=f"how many backups to keep (default {DEFAULT_KEEP})",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Back up the database named by ``SQLITE_PATH``.

    Args:
        argv (Sequence[str] | None): Command-line arguments; None reads them
            from the process.

    Returns:
        int: Process exit status, as described in the module docstring.
    """
    args = _arguments(argv)
    source = Path(os.environ.get("SQLITE_PATH") or "")
    problem = None
    if not source.is_file():
        problem = "database_not_found"
    elif not args.directory.is_dir():
        problem = "directory_not_found"
    elif args.keep < 1:
        problem = "keep_below_one"
    if problem is not None:
        logger.error("backup_not_ready", reason=problem)
        return EXIT_NOT_READY
    try:
        healthy = back_up(
            source, args.directory, keep=args.keep, now=datetime.now(timezone.utc)
        )
    except (BackupError, OSError, sqlite3.Error) as exc:
        logger.error("backup_failed", error=type(exc).__name__)  # noqa: TRY400  # one line for the job log
        return EXIT_FAILED
    return EXIT_OK if healthy else EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
