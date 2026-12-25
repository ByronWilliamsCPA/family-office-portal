# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""SQLite connection factory and schema initialization.

Async readers (route handlers) use ``get_connection``; synchronous writers
(APScheduler jobs and the balance intake's worker-thread write) use
``connect_sync``. Both set WAL journaling and a 5 second busy timeout so
readers never block the single writer.

#CRITICAL: data integrity: WAL allows concurrent async readers alongside one
synchronous writer; two writers would contend on the database lock.
#VERIFY: every write, including the balance intake, goes through
``app.scheduler._WRITE_LOCK`` and the app runs as a single process (uvicorn
``--workers 1``).
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

BUSY_TIMEOUT_MS = 5000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    type        TEXT,
    state       TEXT,
    agent       TEXT,
    status      TEXT,
    next_date   TEXT,
    fetched_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS holdings (
    id              TEXT PRIMARY KEY,
    security_name   TEXT NOT NULL,
    sector          TEXT,
    current_value   REAL,
    allocation_pct  REAL,
    fetched_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS performance (
    date         TEXT PRIMARY KEY,
    total_value  REAL,
    benchmark    REAL,
    fetched_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id          TEXT PRIMARY KEY,
    asset       TEXT NOT NULL,
    quantity    REAL,
    usd_value   REAL,
    fetched_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    category         TEXT NOT NULL,
    entity_id        TEXT,
    document_type    TEXT,
    document_date    TEXT,
    is_confidential  INTEGER NOT NULL DEFAULT 0,
    added_at         TEXT,
    modified_at      TEXT,
    proxy_url        TEXT,
    fetched_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refresh_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    service  TEXT NOT NULL,
    status   TEXT NOT NULL CHECK (status IN ('success', 'error')),
    message  TEXT,
    rows     INTEGER,
    ran_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_refresh_log_service_ran_at
    ON refresh_log (service, ran_at);

-- Current balance snapshot, one row per account (balances are account level).
-- #CRITICAL: financial: values are stored as integer cents to avoid binary
-- floating point drift in totals. #VERIFY writers round with Decimal before
-- converting to cents.
CREATE TABLE IF NOT EXISTS account_balances (
    account_id    TEXT PRIMARY KEY,
    account_name  TEXT NOT NULL,
    entity_id     TEXT,
    category      TEXT NOT NULL,
    source        TEXT NOT NULL,
    value_cents   INTEGER NOT NULL,
    as_of         TEXT NOT NULL,
    fetched_at    TEXT NOT NULL
);

-- Daily history of account balances. This table is durable history,
-- not a cache: it must be included in backups. Past days are never
-- deleted; only the current day's rows are corrected when a delivery
-- replaces an account (app.balances.drop_unreported_from_day).
CREATE TABLE IF NOT EXISTS balances_daily (
    date          TEXT NOT NULL,
    account_id    TEXT NOT NULL,
    entity_id     TEXT,
    category      TEXT NOT NULL,
    value_cents   INTEGER NOT NULL,
    as_of         TEXT NOT NULL,
    PRIMARY KEY (date, account_id)
);
"""


# How long one copy of the database may wait before it is given up.
COPY_TIMEOUT_SECONDS = 60.0

# SQLite's code for "the copy is complete" (a named constant only from 3.11).
_SQLITE_DONE = 101


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """Set WAL journaling and the busy timeout on a synchronous connection.

    Args:
        conn (sqlite3.Connection): Open connection to configure.
    """
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")


def connect_sync(path: str) -> sqlite3.Connection:
    """Open a synchronous connection for scheduler writes.

    Args:
        path (str): SQLite database file path.

    Returns:
        sqlite3.Connection: Connection with WAL and busy timeout applied.
    """
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    _apply_pragmas(conn)
    return conn


# Ordered schema migrations applied after the base schema. Each entry moves
# ``PRAGMA user_version`` to its number. Append new entries; never edit or
# reorder existing ones, because deployed databases have already run them.
MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        ALTER TABLE account_balances ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD';
        ALTER TABLE balances_daily ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD';
        """,
    ),
    (
        2,
        """
        ALTER TABLE account_balances ADD COLUMN reconciled_through TEXT;
        """,
    ),
    (
        3,
        """
        ALTER TABLE entities ADD COLUMN compliance_status TEXT;
        """,
    ),
    (
        4,
        # How long each run took; when each fetched dataset was last brought
        # up to date (a refresh can rightly store no rows, so the rows cannot
        # say); and when each stale-data warning was last logged.
        """
        ALTER TABLE refresh_log ADD COLUMN duration_ms INTEGER;
        CREATE TABLE dataset_refresh (
            dataset       TEXT PRIMARY KEY,
            refreshed_at  TEXT NOT NULL
        );
        CREATE TABLE stale_warnings (
            subject    TEXT PRIMARY KEY,
            warned_at  TEXT NOT NULL
        );
        """,
    ),
)


def schema_version(conn: sqlite3.Connection) -> int:
    """Return the database's applied migration number.

    Args:
        conn (sqlite3.Connection): Open connection.

    Returns:
        int: ``PRAGMA user_version`` (0 for a database with no migrations).
    """
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row else 0


def remove_database_file(path: Path) -> None:
    """Delete a database file and whatever SQLite left beside it.

    Args:
        path (Path): Database file; nothing happens for files that are absent.
    """
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(f"{path.name}{suffix}").unlink(missing_ok=True)


def copy_database(
    conn: sqlite3.Connection,
    target: Path,
    *,
    timeout_seconds: float = COPY_TIMEOUT_SECONDS,
) -> None:
    """Write a consistent copy of an open database to a new file.

    The copy is one self-contained file (no ``-wal`` or ``-shm`` beside it),
    readable only by the user that made it, because it holds balances.

    Args:
        conn (sqlite3.Connection): Database to copy; it may be in use.
        target (Path): File to create. An existing file is replaced.
        timeout_seconds (float): Stop waiting after this long. SQLite's backup
            retries a locked source without end, so without a limit a stuck
            lock would leave the caller waiting with nothing logged. A wait
            that runs out ends in ``sqlite3.OperationalError``; a copy that
            is complete is kept however long it took.
    """
    deadline = time.monotonic() + timeout_seconds

    def _in_time(status: int, _remaining: int, _total: int) -> None:
        if status != _SQLITE_DONE and time.monotonic() > deadline:
            msg = "copying the database took too long"
            raise sqlite3.OperationalError(msg)

    remove_database_file(target)
    target.touch(mode=0o600)
    copy = sqlite3.connect(target)
    try:
        conn.backup(copy, progress=_in_time)
        # The copy inherits WAL mode, which would leave side files behind.
        copy.execute("PRAGMA journal_mode=DELETE")
    finally:
        copy.close()


def _copy_before_migrating(conn: sqlite3.Connection, path: str, version: int) -> None:
    """Keep a copy of the database as it was before an upgrade.

    The copy is named for the version being upgraded from, so a second try
    after a half-finished upgrade does not replace the original. It takes its
    name only once it is whole, so a try that fails leaves an earlier copy as
    it was.

    #CRITICAL: data integrity: ``balances_daily`` cannot be fetched again, so
    an upgrade that cannot make this copy stops the start and leaves the
    database as it was. #VERIFY: tests/unit/test_db.py.

    Args:
        conn (sqlite3.Connection): Open connection to the database.
        path (str): SQLite database file path.
        version (int): Schema version the database is at now.
    """
    target = Path(f"{path}.before-upgrade-from-v{version}")
    partial = target.with_name(f"{target.name}.partial")
    try:
        copy_database(conn, partial)
        partial.replace(target)
    finally:
        remove_database_file(partial)


def init_schema(path: str) -> None:
    """Create the database, then apply any migrations it has not run yet.

    Safe to call on every startup. A database that already existed is copied
    to ``<path>.before-upgrade-from-v<number>`` before it is upgraded.

    Args:
        path (str): SQLite database file path.
    """
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    existed = file.is_file() and file.stat().st_size > 0
    conn = connect_sync(path)
    try:
        current = schema_version(conn)
        if existed and current < MIGRATIONS[-1][0]:
            _copy_before_migrating(conn, path, current)
        conn.executescript(_SCHEMA)
        for version, script in MIGRATIONS:
            if version <= current:
                continue
            conn.executescript(
                f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;"
            )
        conn.commit()
    finally:
        conn.close()


def hold_open(path: str) -> sqlite3.Connection:
    """Open an idle connection to keep for as long as the app runs.

    Every query opens and closes its own connection, and closing the last one
    deletes the ``-wal`` and ``-shm`` files. With the disk full they cannot be
    created again, so every page would fail although the data is readable.
    The connection holds no transaction, so automatic checkpoints still run.

    #EDGE: external resources: a start with the disk already full still fails
    in ``init_schema``. #VERIFY: tests/unit/test_full_disk.py covers a disk
    that fills while the app runs.

    Args:
        path (str): SQLite database file path.

    Returns:
        sqlite3.Connection: The open connection; the caller closes it.
    """
    conn = connect_sync(path)
    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    return conn


def sqlite_path() -> str:
    """Return the configured SQLite path from ``SQLITE_PATH``.

    Returns:
        str: Database file path.

    Raises:
        RuntimeError: If ``SQLITE_PATH`` is not set.
    """
    path = os.environ.get("SQLITE_PATH")
    if not path:
        msg = "SQLITE_PATH is not set"
        raise RuntimeError(msg)
    return path


@asynccontextmanager
async def get_connection() -> AsyncGenerator[aiosqlite.Connection, None]:
    """Open an async read connection to the configured database.

    Yields:
        aiosqlite.Connection: Connection with row access by column name.
    """
    conn = await aiosqlite.connect(sqlite_path(), timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        yield conn
    finally:
        await conn.close()
