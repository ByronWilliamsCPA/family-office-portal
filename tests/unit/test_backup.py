# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The backup command: checked copies, safe rotation, and restore.

Every test uses a real SQLite file. Balances are made up.
"""

from __future__ import annotations

import fcntl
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


def _run(path: Path, sql: str) -> None:
    with closing(db.connect_sync(str(path))) as conn, conn:
        conn.execute(sql)


def _names(store: Path) -> list[str]:
    return sorted(p.name for p in store.iterdir() if p.name != ".backup.lock")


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
    (copy,) = backup.existing_backups(store)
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
    """Losing days is reported, the good copy stays, the bad one is set aside."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    _run(database, "DELETE FROM balances_daily WHERE date > '2026-11-01'")
    with capture_logs() as logs:
        healthy = backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert not healthy
    assert _names(store) == [
        "portal-20261225-183000.db",
        "portal-20261226-183000.db.refused",
    ]
    assert [p.name for p in backup.existing_backups(store)] == [
        "portal-20261225-183000.db"
    ]
    assert logs[-1]["event"] == "backup_history_lost"
    assert logs[-1]["missing_days"] == 2
    assert logs[-1]["held_by"] == ["portal-20261225-183000.db"]


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM balances_daily WHERE account_id = 'a2' AND date < '2026-11-03'",
        "UPDATE balances_daily SET value_cents = 0",
        "DELETE FROM balances_daily WHERE date = '2026-11-01'",
        "DELETE FROM balances_daily WHERE date = '2026-11-03'",
    ],
    ids=["one-account", "zeroed", "old-day", "newest-day-of-an-older-copy"],
)
def test_lost_or_altered_history_is_refused(
    database: Path, store: Path, damage: str
) -> None:
    """Any lost row or changed value of a final day keeps every good copy."""
    _run(
        database,
        "INSERT INTO balances_daily (date, account_id, category, value_cents, as_of) "
        "SELECT date, 'a2', category, 900, as_of FROM balances_daily",
    )
    assert backup.back_up(database, store, keep=1, now=NOW)
    good = backup.existing_backups(store)[0]
    _run(database, damage)
    _add_days(database, 4, 2)
    for day in (1, 2, 3):
        assert not backup.back_up(database, store, keep=1, now=NOW + timedelta(day))
    assert good.exists()
    assert len(list(store.glob("*.refused"))) == 1


def test_new_history_does_not_stand_in_for_lost_history(
    database: Path, store: Path
) -> None:
    """A database that was emptied and filled again is refused, however long."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    good = backup.existing_backups(store)[0]
    _run(database, "DELETE FROM balances_daily")
    _add_days(database, 10, 8)
    assert not backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert good.exists()


def test_the_newest_day_may_still_be_corrected(database: Path, store: Path) -> None:
    """A same-day delivery changes the current day's figures; that is not a loss."""
    assert backup.back_up(database, store, keep=1, now=NOW)
    _run(
        database,
        "UPDATE balances_daily SET value_cents = 7 WHERE date = '2026-11-03'",
    )
    assert backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert len(backup.existing_backups(store)) == 1


def test_two_runs_in_one_second_do_not_overwrite(database: Path, store: Path) -> None:
    """The second run takes the next free name."""
    assert backup.back_up(database, store, keep=5, now=NOW)
    assert backup.back_up(database, store, keep=5, now=NOW)
    assert _names(store) == [
        "portal-20261225-183000.db",
        "portal-20261225-183001.db",
    ]


def test_a_run_that_overlaps_another_does_nothing(
    database: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only one run at a time may write in the directory."""
    monkeypatch.setenv("SQLITE_PATH", str(database))
    partial = store / "portal-20261225-183000.db.partial"
    partial.write_bytes(b"the other run is writing this")
    with (store / ".backup.lock").open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        with capture_logs() as logs:
            assert backup.main([str(store)]) == backup.EXIT_FAILED
    assert _names(store) == [partial.name]
    assert logs[-1]["reason"] == "already_running"


def test_an_older_backup_that_cannot_be_read_stops_rotation(
    database: Path, store: Path
) -> None:
    """What cannot be checked is not deleted; the new copy is still kept."""
    damaged = store / "portal-20261201-000000.db"
    damaged.write_bytes(b"not a database" * 100)
    with capture_logs() as logs:
        assert not backup.back_up(database, store, keep=1, now=NOW)
    assert _names(store) == [damaged.name, "portal-20261225-183000.db"]
    assert logs[-1]["event"] == "backup_unreadable"
    assert logs[-1]["files"] == [damaged.name]


def test_a_backup_dated_in_the_future_never_costs_the_new_one(
    database: Path, store: Path
) -> None:
    """After a wrong clock the new copy is kept and nothing is deleted."""
    for day in range(2):
        assert backup.back_up(database, store, keep=5, now=NOW + timedelta(365 + day))
    with capture_logs() as logs:
        assert not backup.back_up(database, store, keep=1, now=NOW)
    assert (store / "portal-20261225-183000.db").exists()
    assert len(backup.existing_backups(store)) == 3
    assert logs[-1]["event"] == "backup_dated_in_the_future"


def test_a_copy_that_cannot_finish_gives_up(database: Path, store: Path) -> None:
    """A source that stays locked must not leave the command waiting for good."""
    target = store / "copy.db"
    with closing(sqlite3.connect(database)) as holder:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        with holder:
            holder.execute("DELETE FROM balances_daily WHERE date = 'none'")
            holder.execute("UPDATE balances_daily SET value_cents = value_cents")
        with (
            closing(sqlite3.connect(database, timeout=0)) as conn,
            pytest.raises(sqlite3.OperationalError, match="too long"),
        ):
            db.copy_database(conn, target, timeout_seconds=0.2)


def test_a_slow_copy_that_finished_is_kept(database: Path, store: Path) -> None:
    """The time limit ends a wait; it does not throw away a complete copy."""
    target = store / "copy.db"
    with closing(sqlite3.connect(database)) as conn:
        db.copy_database(conn, target, timeout_seconds=-1)
    assert len(backup.history_dates(target)) == 3


def test_refused_copies_are_not_lost_to_a_later_worse_one(
    database: Path, store: Path
) -> None:
    """While runs are refused, the refused copy holds the newest days."""
    assert backup.back_up(database, store, keep=5, now=NOW)
    _run(
        database, "UPDATE balances_daily SET value_cents = 1 WHERE date < '2026-11-03'"
    )
    _add_days(database, 4, 6)
    assert not backup.back_up(database, store, keep=5, now=NOW + timedelta(days=1))
    (first,) = store.glob("*.refused")
    _add_days(database, 10, 2)
    assert not backup.back_up(database, store, keep=5, now=NOW + timedelta(days=2))
    (second,) = store.glob("*.refused")
    assert second != first
    _run(database, "DELETE FROM balances_daily")
    _add_days(database, 20, 1)
    assert not backup.back_up(database, store, keep=5, now=NOW + timedelta(days=3))
    assert second.exists()
    assert len(backup.history_dates(second)) == 11
    assert len(list(store.glob("*.refused"))) == 2


@pytest.mark.parametrize("zone", ["UTC", "America/Los_Angeles"])
def test_today_may_change_even_with_a_later_row(
    database: Path, store: Path, monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    """A row dated ahead must not make today's ordinary deliveries look like loss."""
    monkeypatch.setenv("DISPLAY_TIMEZONE", zone)
    _run(
        database,
        "UPDATE balances_daily SET date = '2027-05-01' WHERE date = '2026-11-01'",
    )
    _run(
        database,
        "UPDATE balances_daily SET date = '2026-12-25' WHERE date = '2026-11-03'",
    )
    assert backup.back_up(database, store, keep=5, now=NOW)
    _run(
        database, "UPDATE balances_daily SET value_cents = 7 WHERE date = '2026-12-25'"
    )
    assert backup.back_up(database, store, keep=5, now=NOW + timedelta(days=1))


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM balances_daily WHERE account_id = 'b:1' AND date = '2026-11-04'",
        "UPDATE balances_daily SET currency = 'EUR' WHERE date = '2026-11-01'",
    ],
    ids=["a-whole-provider-on-the-newest-day", "currency"],
)
def test_a_lost_provider_or_currency_is_refused(
    database: Path, store: Path, damage: str
) -> None:
    """Neither can come from an ordinary delivery."""
    _run(
        database,
        "INSERT INTO balances_daily (date, account_id, category, value_cents, as_of) "
        "VALUES ('2026-11-04', 'a:1', 'Cash', 1, '2026-11-04'), "
        "('2026-11-04', 'b:1', 'Cash', 2, '2026-11-04')",
    )
    assert backup.back_up(database, store, keep=1, now=NOW)
    good = backup.existing_backups(store)[0]
    _run(database, damage)
    assert not backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert good.exists()


def test_a_backup_without_a_currency_column_is_still_compared(
    database: Path, store: Path
) -> None:
    """A copy made before the first schema upgrade holds US dollars only."""
    old = store / "portal-20261201-000000.db"
    with closing(sqlite3.connect(old)) as conn, conn:
        conn.execute(
            "CREATE TABLE balances_daily (date TEXT, account_id TEXT, "
            "entity_id TEXT, category TEXT, value_cents INTEGER, as_of TEXT)"
        )
        conn.execute(
            "INSERT INTO balances_daily VALUES "
            "('2026-11-01', 'a1', NULL, 'Cash', 100, '2026-11-01')"
        )
    assert backup.back_up(database, store, keep=5, now=NOW)


def test_a_file_with_an_impossible_date_is_left_alone(
    database: Path, store: Path
) -> None:
    """A hand-made name that is no date is not one of ours."""
    odd = store / "portal-20261399-000000.db"
    odd.write_bytes(b"x")
    assert backup.back_up(database, store, keep=1, now=NOW)
    assert odd.exists()
    assert odd not in backup.existing_backups(store)


def test_a_failed_delete_is_not_reported_as_no_backup(
    database: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new copy exists even when an old one cannot be removed."""
    assert backup.back_up(database, store, keep=5, now=NOW)
    old = backup.existing_backups(store)[0]
    real_unlink = type(old).unlink

    def _refuse(path: Path, *, missing_ok: bool = False) -> None:
        if path == old:
            raise PermissionError
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(type(old), "unlink", _refuse)
    with capture_logs() as logs:
        assert not backup.back_up(database, store, keep=1, now=NOW + timedelta(days=1))
    assert logs[-1]["event"] == "backup_rotation_failed"
    assert logs[-1]["files"] == [old.name]
    assert len(backup.existing_backups(store)) == 2


def test_the_lock_needs_no_write_access_and_is_readable_by_others(
    database: Path, store: Path
) -> None:
    """A run made by another user must not stop every later one."""
    lock = store / ".backup.lock"
    lock.touch(mode=0o400)
    assert backup.back_up(database, store, keep=5, now=NOW)
    assert lock.stat().st_mode & 0o044


def test_side_files_of_a_failed_run_are_cleared(database: Path, store: Path) -> None:
    """A full disk can leave them behind, under any earlier name."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        (store / f"portal-20261224-183000.db.partial{suffix}").write_bytes(b"x")
    assert backup.back_up(database, store, keep=5, now=NOW)
    assert _names(store) == ["portal-20261225-183000.db"]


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
    assert len(_names(store)) == 1
    assert logs[-1]["event"] == "backup_failed"


def test_a_backup_can_be_restored(database: Path, store: Path) -> None:
    """The documented restore: copy the file into place and start."""
    assert backup.back_up(database, store, keep=5, now=NOW)
    for path in database.parent.iterdir():
        path.unlink()
    (copy,) = backup.existing_backups(store)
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
