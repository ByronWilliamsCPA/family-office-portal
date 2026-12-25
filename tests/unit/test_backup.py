# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The backup command: checked copies, safe rotation, and restore.

Every test uses a real SQLite file. Balances are made up.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from app import backup, db

if TYPE_CHECKING:
    from pathlib import Path

NOW = datetime(2026, 12, 25, 18, 30, tzinfo=timezone.utc)


def _add_days(path: Path, first: int, count: int) -> None:
    with closing(db.connect_sync(str(path))) as conn, conn:
        conn.executemany(
            "INSERT INTO balances_daily (date, account_id, category, "
            "value_cents, as_of) "
            "VALUES (?, 'a1', 'Cash', 100, '2026-11-01')",
            [(f"2026-11-{day:02d}",) for day in range(first, first + count)],
        )


@pytest.fixture
def database(tmp_path: Path) -> Path:
    """Return a live database holding three days of history."""
    path = tmp_path / "data" / "portal.db"
    db.init_schema(str(path))
    _add_days(path, 1, 3)
    return path


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """Return an empty backup directory."""
    directory = tmp_path / "backups"
    directory.mkdir()
    return directory


def test_backup_holds_writes_still_in_the_write_ahead_log(
    database: Path, store: Path
) -> None:
    """The copy is whole while the portal keeps the database open."""
    with closing(db.connect_sync(str(database))) as open_portal:
        open_portal.execute("SELECT 1 FROM balances_daily").fetchall()
        _add_days(database, 4, 1)
        assert backup.back_up(database, store, keep=5, now=NOW)
    (copy,) = store.iterdir()
    assert copy.name == "portal-20261225-183000.db"
    assert len(backup.history_dates(copy)) == 4
    assert copy.stat().st_mode & 0o077 == 0


def test_only_the_newest_backups_are_kept(database: Path, store: Path) -> None:
    """Rotation deletes the oldest backups and nothing else in the directory."""
    note = store / "read-me.txt"
    note.write_text("not a backup", encoding="utf-8")
    for day in range(4):
        assert backup.back_up(database, store, keep=2, now=NOW + timedelta(days=day))
    assert [p.name for p in backup.existing_backups(store)] == [
        "portal-20261227-183000.db",
        "portal-20261228-183000.db",
    ]
    assert note.exists()


def test_shrunken_history_deletes_nothing(database: Path, store: Path) -> None:
    """Losing days is reported, and the longer history stays on disk."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute("DELETE FROM balances_daily WHERE date > '2026-11-01'")
    with capture_logs() as logs:
        healthy = backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert not healthy
    assert [len(backup.history_dates(p)) for p in backup.existing_backups(store)] == [
        3,
        1,
    ]
    assert logs[-1]["event"] == "backup_history_shrank"


def test_a_rejected_copy_never_becomes_the_baseline(
    database: Path, store: Path
) -> None:
    """The run after a loss is refused too, so good history is never rotated out."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    good = backup.existing_backups(store)[0]
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute("DELETE FROM balances_daily WHERE date > '2026-11-01'")
    for day in (1, 2, 3):
        assert not backup.back_up(database, store, keep=1, now=NOW + timedelta(day))
    assert good.exists()


def test_new_history_does_not_stand_in_for_lost_history(
    database: Path, store: Path
) -> None:
    """A database that was emptied and filled again is refused, however long."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    good = backup.existing_backups(store)[0]
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute("DELETE FROM balances_daily")
    _add_days(database, 10, 8)
    assert not backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert good.exists()


def test_the_newest_day_may_be_corrected_away(database: Path, store: Path) -> None:
    """A same-day delivery can empty the current day without any history lost."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute("DELETE FROM balances_daily WHERE date = '2026-11-03'")
    assert backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert len(backup.existing_backups(store)) == 1


def test_two_runs_in_one_second_do_not_overwrite(database: Path, store: Path) -> None:
    """The second run takes the next free name."""
    assert backup.back_up(database, store, keep=5, now=NOW)
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute("DELETE FROM balances_daily")
    assert not backup.back_up(database, store, keep=5, now=NOW)
    assert [
        (p.name, len(backup.history_dates(p))) for p in backup.existing_backups(store)
    ] == [("portal-20261225-183000.db", 3), ("portal-20261225-183001.db", 0)]


def test_a_replaced_account_is_not_a_shrunken_history(
    database: Path, store: Path
) -> None:
    """Fewer rows on the same days is normal and rotation goes on."""
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute(
            "INSERT INTO balances_daily (date, account_id, category, "
            "value_cents, as_of) "
            "VALUES ('2026-11-03', 'a2', 'Cash', 1, '2026-11-03')"
        )
    assert backup.back_up(database, store, keep=1, now=NOW)
    with closing(db.connect_sync(str(database))) as conn, conn:
        conn.execute("DELETE FROM balances_daily WHERE account_id = 'a2'")
    assert backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert len(backup.existing_backups(store)) == 1


def test_an_unreadable_older_backup_does_not_stop_the_next(
    database: Path, store: Path
) -> None:
    """A damaged old file is reported by name and passed over."""
    (store / "portal-20261201-000000.db").write_bytes(b"not a database" * 100)
    with capture_logs() as logs:
        assert backup.back_up(database, store, keep=5, now=NOW)
    assert logs[0]["event"] == "backup_unreadable"


def test_an_interrupted_copy_is_cleared_and_never_counted(
    database: Path, store: Path
) -> None:
    """A half-written file from a crash is not a backup."""
    partial = store / "portal-20261224-183000.db.partial"
    partial.write_bytes(b"half")
    assert backup.existing_backups(store) == []
    assert backup.back_up(database, store, keep=5, now=NOW)
    assert not partial.exists()


def test_a_damaged_database_fails_and_keeps_old_backups(
    database: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Damage is caught before anything is renamed or deleted."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    size = database.stat().st_size
    with database.open("r+b") as raw:
        raw.seek(4096)
        raw.write(b"\xff" * (size - 4096))
    monkeypatch.setenv("SQLITE_PATH", str(database))
    with capture_logs() as logs:
        assert backup.main([str(store), "--keep", "1"]) == backup.EXIT_FAILED
    assert [p.name for p in store.iterdir()] == ["portal-20261225-183000.db"]
    assert logs[-1]["event"] == "backup_failed"


def test_a_backup_can_be_restored(database: Path, store: Path) -> None:
    """The documented restore: copy the file into place and start."""
    assert backup.back_up(database, store, keep=5, now=NOW)
    for path in database.parent.iterdir():
        path.unlink()
    (copy,) = store.iterdir()
    database.write_bytes(copy.read_bytes())
    db.init_schema(str(database))
    assert len(backup.history_dates(database)) == 3


def test_command_makes_a_backup(
    database: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command reads SQLITE_PATH and exits 0."""
    monkeypatch.setenv("SQLITE_PATH", str(database))
    assert backup.main([str(store)]) == backup.EXIT_OK
    assert len(backup.existing_backups(store)) == 1


@pytest.mark.parametrize("case", ["unset", "missing", "directory", "keep"])
def test_command_says_when_it_is_not_set_up(
    database: Path, store: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A wrong path exits 2 and never creates a database or a directory."""
    monkeypatch.setenv("SQLITE_PATH", str(database))
    arguments = [str(store)]
    if case == "unset":
        monkeypatch.delenv("SQLITE_PATH")
    elif case == "missing":
        monkeypatch.setenv("SQLITE_PATH", str(database.with_name("typo.db")))
    elif case == "directory":
        arguments = [str(store / "nowhere")]
    else:
        arguments += ["--keep", "0"]
    assert backup.main(arguments) == backup.EXIT_NOT_READY
    assert list(store.iterdir()) == []
    assert not database.with_name("typo.db").exists()
