# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Back up the portal's database: ``python -m app.backup <directory>``.

``balances_daily`` is the one table no source can supply again, so this makes
a verified copy and only then retires old ones. It is a command for the
deployment to schedule once a day, never called by the web process. It is
safe while the portal runs: SQLite's online backup reads one consistent
snapshot and does not block the writer.

Each run writes ``portal-YYYYMMDD-HHMMSS.db`` (UTC), a single self-contained
file readable only by the user that made it. The copy gets that name only
after it has been checked, so a file with that name is always a whole backup
that had every earlier day. A copy that lost history is kept apart, as
``portal-....db.refused``, and is never counted as a backup.

Exit status: 0 when the backup was made; 1 when it could not be made or
checked, or when something is wrong enough that no old backup was deleted
(history missing or changed, an unreadable older backup, a backup dated in the
future, another run still going); 2 when the command is not set up properly.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from app.db import copy_database, remove_database_file

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

logger = structlog.get_logger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_READY = 2

DEFAULT_KEEP = 30

# A backup named this much later than now means a clock was wrong. The margin
# covers runs that took the next free second.
_CLOCK_MARGIN = timedelta(hours=1)

_NAME = re.compile(r"portal-(\d{8}-\d{6})\.db")
_LEFTOVER = re.compile(r"portal-\d{8}-\d{6}\.db\.partial(-wal|-shm|-journal)?")
_REFUSED = re.compile(r"portal-\d{8}-\d{6}\.db\.refused")
_LOCK_NAME = ".backup.lock"

# Days of the old backup that the new copy lost: a row of a day that was
# already final is gone or changed, or a whole day is gone.
_LOST_DAYS = """
SELECT date FROM (
    SELECT date, account_id, value_cents FROM main.balances_daily
     WHERE date < (SELECT MAX(date) FROM main.balances_daily)
    EXCEPT
    SELECT date, account_id, value_cents FROM fresh.balances_daily
)
UNION
SELECT date FROM (
    SELECT date FROM main.balances_daily
    EXCEPT
    SELECT date FROM fresh.balances_daily
)
"""


class BackupError(Exception):
    """A backup could not be made or did not pass its checks."""


def _open_existing(path: Path, mode: str = "rw") -> sqlite3.Connection:
    """Open a database without ever creating one.

    A plain ``connect`` on a mistyped path makes an empty file, which would
    then be backed up as if it were the real thing.

    Args:
        path (Path): Database file.
        mode (str): SQLite URI mode, ``rw`` or ``ro``.

    Returns:
        sqlite3.Connection: Open connection.
    """
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)


def history_dates(path: Path) -> frozenset[str]:
    """Read which days of balance history a database file holds.

    Args:
        path (Path): Database or backup file.

    Returns:
        frozenset[str]: The different dates in ``balances_daily``.
    """
    with closing(_open_existing(path)) as conn:
        rows = conn.execute("SELECT DISTINCT date FROM balances_daily").fetchall()
    return frozenset(str(row[0]) for row in rows)


def _lost_days(backup: Path, fresh: Path) -> set[str]:
    """Return the days of ``backup`` that ``fresh`` no longer holds as they were.

    A day is final once a later one exists. The newest day of a backup may
    still be corrected by a same-day delivery, so only its presence is
    required.

    Args:
        backup (Path): An earlier backup.
        fresh (Path): The copy just made.

    Returns:
        set[str]: Dates with missing or altered history; empty when all is well.
    """
    with closing(_open_existing(backup, "ro")) as conn:
        conn.execute(
            "ATTACH DATABASE ? AS fresh", (f"{fresh.resolve().as_uri()}?mode=ro",)
        )
        return {str(row[0]) for row in conn.execute(_LOST_DAYS)}


def _compare(backups: list[Path], fresh: Path) -> tuple[set[str], list[str], list[str]]:
    """Check the new copy against every kept backup.

    Every kept backup counts, not only the latest, so one run can never lower
    the measure for the next.

    Args:
        backups (list[Path]): Finished backup files.
        fresh (Path): The copy just made.

    Returns:
        tuple[set[str], list[str], list[str]]: Lost days, the names of the
        backups that still hold them, and the names of unreadable backups.
    """
    lost: set[str] = set()
    holders: list[str] = []
    unreadable: list[str] = []
    for path in backups:
        try:
            days = _lost_days(path, fresh)
        except sqlite3.Error:
            unreadable.append(path.name)
            continue
        if days:
            lost |= days
            holders.append(path.name)
    return lost, holders, unreadable


def existing_backups(directory: Path) -> list[Path]:
    """List finished backups, oldest first.

    Only names this command gives a checked copy are listed, so any other file
    in the directory is never counted or deleted.

    Args:
        directory (Path): Backup directory.

    Returns:
        list[Path]: Backup files in date order.
    """
    return sorted(p for p in directory.iterdir() if _NAME.fullmatch(p.name))


def _dated_after(path: Path, moment: datetime) -> bool:
    """Return whether a backup's name gives a time after ``moment``."""
    match = _NAME.fullmatch(path.name)
    if match is None:
        return False
    stamp = datetime.strptime(match[1], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    return stamp > moment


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


@contextmanager
def _only_run(directory: Path) -> Generator[None, None, None]:
    """Hold the directory's lock, so that two runs never work in it at once.

    Args:
        directory (Path): Backup directory.

    Yields:
        None: While the lock is held.

    Raises:
        BackupError: When another run holds it.
    """
    with (directory / _LOCK_NAME).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            msg = "already_running"
            raise BackupError(msg) from exc
        yield


def _set_aside(partial: Path, directory: Path, name: str) -> str:
    """Keep a refused copy under a name no one will restore by mistake.

    Only the latest is kept: it is the live data as it is now.

    Args:
        partial (Path): The refused copy.
        directory (Path): Backup directory.
        name (str): The backup name the copy would have had.

    Returns:
        str: The name it was given.
    """
    for old in directory.iterdir():
        if _REFUSED.fullmatch(old.name):
            old.unlink()
    target = directory / f"{name}.refused"
    partial.replace(target)
    return target.name


def back_up(source: Path, directory: Path, *, keep: int, now: datetime) -> bool:
    """Make one checked backup, then delete the oldest beyond ``keep``.

    #CRITICAL: data integrity: old backups are deleted only after the new one
    passed its checks, holds every final row the kept backups hold, and every
    one of those could be read. A damaged, emptied or recreated database can
    therefore never push good history out. The file written by this run is
    never deleted by it, and no finished backup is written over.
    #VERIFY: tests/unit/test_backup.py covers lost and altered rows, a
    recreated database, an unreadable backup, a wrong clock and two runs.

    Args:
        source (Path): Live database file.
        directory (Path): Existing directory to write to.
        keep (int): How many backups to keep, at least 1.
        now (datetime): Time used in the file name.

    Returns:
        bool: True when all is well, False when something kept the old
        backups from being rotated.
    """
    with _only_run(directory):
        for leftover in directory.iterdir():
            if _LEFTOVER.fullmatch(leftover.name):
                leftover.unlink()
        before = existing_backups(directory)
        name = _free_name(directory, now)
        partial = directory / f"{name}.partial"
        try:
            days = len(_write_checked_copy(source, partial))
            lost, holders, unreadable = _compare(before, partial)
            if lost:
                logger.error(
                    "backup_history_lost",
                    file=_set_aside(partial, directory, name),
                    missing_days=len(lost),
                    first=min(lost),
                    last=max(lost),
                    held_by=holders,
                )
                return False
            partial.replace(directory / name)
        finally:
            remove_database_file(partial)
        if unreadable:
            logger.error("backup_unreadable", file=name, files=unreadable)
            return False
        future = [p.name for p in before if _dated_after(p, now + _CLOCK_MARGIN)]
        if future:
            logger.error("backup_dated_in_the_future", file=name, files=future)
            return False
        # ``before`` does not hold the new file, so it is never among these.
        deleted = before[: max(len(before) - (keep - 1), 0)]
        for old in deleted:
            old.unlink()
    logger.info("backup_done", file=name, days=days, deleted=len(deleted))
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
        reason = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        logger.error("backup_failed", reason=reason)  # noqa: TRY400  # one line for the job log
        return EXIT_FAILED
    return EXIT_OK if healthy else EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
