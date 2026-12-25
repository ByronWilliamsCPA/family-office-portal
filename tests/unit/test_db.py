# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
# ruff: noqa: TC003
"""Unit tests for ``app.db``: SQLite connection factory and schema initialization.

Spec contract (from ``docs/planning/tech-spec.md`` §3 and ``CLAUDE.md``):

* Schema initialization creates the six tables: ``entities``, ``holdings``,
  ``performance``, ``positions``, ``documents``, ``refresh_log``.
* ``PRAGMA journal_mode=WAL`` is set on every connection.
* ``PRAGMA busy_timeout=5000`` is set on every connection.
* Schema initialization is idempotent (safe to call repeatedly).

These tests use ``pytest.importorskip`` so they skip gracefully until Phase 1
implements ``app.db``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

db = pytest.importorskip("app.db")


EXPECTED_TABLES = frozenset(
    {
        "entities",
        "holdings",
        "performance",
        "positions",
        "documents",
        "refresh_log",
    }
)


# --------------------------------------------------------------------------- #
# init_schema
# --------------------------------------------------------------------------- #


def _table_names(path: Path) -> set[str]:
    """Return the set of user table names in the SQLite file at ``path``.

    # noqa
    """
    with sqlite3.connect(path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    return {row[0] for row in rows}


def test_init_schema_creates_all_required_tables(tmp_db_path: Path) -> None:
    """All six spec-required tables exist after a fresh init.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    assert EXPECTED_TABLES.issubset(_table_names(tmp_db_path))


def test_init_schema_is_idempotent(tmp_db_path: Path) -> None:
    """Running init twice does not raise and leaves the schema intact.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    db.init_schema(str(tmp_db_path))
    assert EXPECTED_TABLES.issubset(_table_names(tmp_db_path))


def test_init_schema_creates_database_file(tmp_db_path: Path) -> None:
    """The SQLite file is created if absent.

    # noqa
    """
    assert not tmp_db_path.exists()
    db.init_schema(str(tmp_db_path))
    assert tmp_db_path.exists()


def test_entities_table_has_required_columns(tmp_db_path: Path) -> None:
    """The entities table has all spec-required columns.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(entities)")}
    required = {"id", "name", "type", "state", "status", "next_date", "fetched_at"}
    assert required.issubset(cols)


def test_documents_table_has_required_columns(tmp_db_path: Path) -> None:
    """The documents table has all spec-required columns.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
    required = {"id", "name", "category", "added_at", "proxy_url", "fetched_at"}
    assert required.issubset(cols)


def test_refresh_log_table_has_required_columns(tmp_db_path: Path) -> None:
    """The refresh_log table has all spec-required columns.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(refresh_log)")}
    required = {"id", "service", "status", "ran_at"}
    assert required.issubset(cols)


# --------------------------------------------------------------------------- #
# Connection pragmas (WAL + busy_timeout)
# --------------------------------------------------------------------------- #


@pytest.fixture
def configured_db(
    tmp_db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Init the schema and point ``SQLITE_PATH`` at it for ``get_connection()``.

    Without this, ``db.get_connection()`` (which reads ``SQLITE_PATH`` from
    env) would open a different file than ``init_schema`` just populated.

    # noqa
    """
    monkeypatch.setenv("SQLITE_PATH", str(tmp_db_path))
    db.init_schema(str(tmp_db_path))
    return tmp_db_path


async def test_async_connection_uses_wal_journal(configured_db: Path) -> None:
    """Async readers must be on a WAL-mode database (concurrent reads safe).

    # noqa
    """
    del configured_db
    async with db.get_connection() as conn:
        cursor = await conn.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()
    assert row is not None
    assert str(row[0]).lower() == "wal"


async def test_async_connection_sets_busy_timeout(configured_db: Path) -> None:
    """The connection's busy_timeout is at least the spec-required 5000 ms.

    # noqa
    """
    del configured_db
    async with db.get_connection() as conn:
        cursor = await conn.execute("PRAGMA busy_timeout")
        row = await cursor.fetchone()
    assert row is not None
    assert int(row[0]) >= 5000


async def test_async_connection_round_trip_select(configured_db: Path) -> None:
    """A trivial SELECT through the async connection returns the expected row.

    # noqa
    """
    del configured_db
    async with db.get_connection() as conn:
        cursor = await conn.execute("SELECT 1")
        row = await cursor.fetchone()
    assert row is not None
    assert row[0] == 1


# Takes a freshly built database back to before version 4, so the tests below
# can stand it up as an older one.
_UNDO_MIGRATION_FOUR = (
    "ALTER TABLE refresh_log DROP COLUMN duration_ms;"
    "DROP TABLE dataset_refresh;"
    "DROP TABLE stale_warnings;"
)


def test_migrations_add_currency_and_set_version(tmp_db_path: Path) -> None:
    """Migrations run once, add ``currency``, and record the schema version.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        assert db.schema_version(conn) == db.MIGRATIONS[-1][0]
        for table in ("account_balances", "balances_daily"):
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            assert "currency" in columns


def test_migration_two_adds_reconciled_through_to_an_older_database(
    tmp_db_path: Path,
) -> None:
    """A database already at version 1 gains the column and keeps its rows.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executescript(
            "ALTER TABLE account_balances DROP COLUMN reconciled_through;"
            "ALTER TABLE entities DROP COLUMN compliance_status;"
            f"{_UNDO_MIGRATION_FOUR}"
            "PRAGMA user_version = 1;"
        )
        conn.execute(
            "INSERT INTO account_balances (account_id, account_name, category, "
            "source, value_cents, as_of, fetched_at) VALUES "
            "('pp:a', 'Example', 'Cash', 'manual_mark', 5, '2026-01-01', 'x')"
        )
    db.init_schema(str(tmp_db_path))
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(account_balances)")}
        row = conn.execute(
            "SELECT value_cents, reconciled_through FROM account_balances"
        ).fetchone()
        version = db.schema_version(conn)
    assert version == db.MIGRATIONS[-1][0]
    assert version >= 2
    assert "reconciled_through" in columns
    assert row == (5, None)


def test_migration_three_adds_compliance_status_to_an_older_database(
    tmp_db_path: Path,
) -> None:
    """A database at version 2 gains ``compliance_status`` and keeps its rows.

    # noqa
    """
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executescript(
            "ALTER TABLE entities DROP COLUMN compliance_status;"
            f"{_UNDO_MIGRATION_FOUR}"
            "PRAGMA user_version = 2;"
        )
        conn.execute(
            "INSERT INTO entities (id, name, status, next_date, fetched_at) "
            "VALUES ('e1', 'Example LLC', 'active', '2026-12-01', 'x')"
        )
    db.init_schema(str(tmp_db_path))
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(entities)")}
        row = conn.execute(
            "SELECT name, next_date, compliance_status FROM entities"
        ).fetchone()
        version = db.schema_version(conn)
    assert version == db.MIGRATIONS[-1][0]
    assert version >= 3
    assert "compliance_status" in columns
    assert row == ("Example LLC", "2026-12-01", None)


def test_a_new_database_is_not_copied(tmp_db_path: Path) -> None:
    """Only an upgrade of an existing database makes a copy."""
    db.init_schema(str(tmp_db_path))
    db.init_schema(str(tmp_db_path))
    assert not list(tmp_db_path.parent.glob("*.before-upgrade*"))


def test_an_upgrade_keeps_a_copy_of_the_older_database(tmp_db_path: Path) -> None:
    """The copy holds the data and the schema number from before the upgrade."""
    latest = db.MIGRATIONS[-1][0]
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executescript(db._SCHEMA)  # noqa: SLF001
        conn.executescript(db.MIGRATIONS[0][1])
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO balances_daily (date, account_id, category, "
            "value_cents, as_of) "
            "VALUES ('2026-11-01', 'a1', 'Cash', 100, '2026-11-01')"
        )
    db.init_schema(str(tmp_db_path))
    copy = tmp_db_path.with_name(f"{tmp_db_path.name}.before-upgrade-from-v1")
    with sqlite3.connect(copy) as conn:
        assert db.schema_version(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM balances_daily").fetchone() == (1,)
    with sqlite3.connect(tmp_db_path) as conn:
        assert db.schema_version(conn) == latest


def test_a_later_start_leaves_an_older_upgrade_copy_as_it_was(
    tmp_db_path: Path,
) -> None:
    """A start that keeps the schema number copies nothing.

    So a ``before-upgrade`` file can be far older than the last upgrade, which
    is why the runbook rolls back to a backup instead.
    """
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executescript(db._SCHEMA)  # noqa: SLF001
    db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        conn.execute(
            "INSERT INTO balances_daily (date, account_id, category, "
            "value_cents, as_of) "
            "VALUES ('2026-11-01', 'a1', 'Cash', 100, '2026-11-01')"
        )
    db.init_schema(str(tmp_db_path))
    copies = [p.name for p in tmp_db_path.parent.glob("*.before-upgrade*")]
    assert copies == [f"{tmp_db_path.name}.before-upgrade-from-v0"]
    with sqlite3.connect(tmp_db_path.with_name(copies[0])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM balances_daily").fetchone() == (0,)


def test_a_database_from_a_newer_release_keeps_its_schema_number(
    tmp_db_path: Path,
) -> None:
    """After a roll back, the database and its copies keep the higher number."""
    db.init_schema(str(tmp_db_path))
    newer = db.MIGRATIONS[-1][0] + 1
    with sqlite3.connect(tmp_db_path) as conn:
        conn.execute(f"PRAGMA user_version = {newer}")
    db.init_schema(str(tmp_db_path))
    assert not list(tmp_db_path.parent.glob("*.before-upgrade*"))
    copy = tmp_db_path.with_name("copy.db")
    with sqlite3.connect(tmp_db_path) as conn:
        assert db.schema_version(conn) == newer
        db.copy_database(conn, copy)
    with sqlite3.connect(copy) as conn:
        assert db.schema_version(conn) == newer


def test_an_upgrade_that_cannot_be_copied_changes_nothing(
    tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a copy the start stops and the database stays as it was."""
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executescript(db._SCHEMA)  # noqa: SLF001

    def _full(*_args: object) -> None:
        msg = "database or disk is full"
        raise sqlite3.OperationalError(msg)

    monkeypatch.setattr(db, "copy_database", _full)
    with pytest.raises(sqlite3.OperationalError):
        db.init_schema(str(tmp_db_path))
    with sqlite3.connect(tmp_db_path) as conn:
        assert db.schema_version(conn) == 0


def test_a_failed_copy_leaves_the_earlier_one_whole(
    tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry that runs out of disk must not destroy the first recovery copy."""
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executescript(db._SCHEMA)  # noqa: SLF001
    copy = tmp_db_path.with_name(f"{tmp_db_path.name}.before-upgrade-from-v0")
    copy.write_bytes(b"first recovery copy")

    def _half(_conn: object, target: Path) -> None:
        target.write_bytes(b"half")
        msg = "database or disk is full"
        raise sqlite3.OperationalError(msg)

    monkeypatch.setattr(db, "copy_database", _half)
    with pytest.raises(sqlite3.OperationalError):
        db.init_schema(str(tmp_db_path))
    assert copy.read_bytes() == b"first recovery copy"
    assert sorted(p.name for p in tmp_db_path.parent.glob("*.before*")) == [copy.name]
