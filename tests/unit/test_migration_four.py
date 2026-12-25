# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Upgrading a populated version 3 database to version 4 keeps every row.

Version 4 adds the refresh duration, the time each fetched dataset was last
brought up to date, and the record of stale-data warnings already logged.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

from app import db

if TYPE_CHECKING:
    from pathlib import Path

_STAMP = "2026-12-01T00:00:00+00:00"

# One or two made-up rows for every table a version 3 database holds.
_ROWS = f"""
INSERT INTO entities (id, name, type, state, agent, status, next_date, fetched_at,
    compliance_status)
    VALUES ('e1', 'Example LLC', 'llc', 'WY', 'Agent', 'active', '2027-01-01',
    '{_STAMP}', 'current');
INSERT INTO holdings VALUES ('h1', 'Example Fund', 'Mixed', 10.5, 1.0, '{_STAMP}');
INSERT INTO performance VALUES ('2026-11-30', 10.5, 9.5, '{_STAMP}');
INSERT INTO positions VALUES ('p1', 'COIN', 1.5, 20.0, '{_STAMP}');
INSERT INTO documents VALUES ('d1', 'Example title', 'LLCs', 'e1', 'deed',
    '2026-01-01', 0, '{_STAMP}', '{_STAMP}', '/documents/d1/preview', '{_STAMP}');
INSERT INTO refresh_log (service, status, message, rows, ran_at)
    VALUES ('llc-manager', 'success', NULL, 1, '{_STAMP}');
INSERT INTO refresh_log (service, status, message, rows, ran_at)
    VALUES ('xero_crypto', 'error', 'ConnectError', NULL, '{_STAMP}');
INSERT INTO account_balances (account_id, account_name, entity_id, category, source,
    value_cents, as_of, fetched_at, currency, reconciled_through)
    VALUES ('pp:a', 'Example account', 'e1', 'Cash', 'manual_mark', 5,
    '2026-01-01', '{_STAMP}', 'USD', '2026-01-01');
INSERT INTO balances_daily (date, account_id, entity_id, category, value_cents, as_of,
    currency)
    VALUES ('2026-11-01', 'pp:a', 'e1', 'Cash', 4, '2026-11-01', 'USD');
INSERT INTO balances_daily (date, account_id, entity_id, category, value_cents, as_of,
    currency)
    VALUES ('2026-11-02', 'pp:a', 'e1', 'Cash', 5, '2026-11-02', 'USD');
"""


def _version_three(path: Path) -> None:
    """Build a populated database exactly as version 3 left it."""
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(db._SCHEMA)  # noqa: SLF001
        for version, script in db.MIGRATIONS:
            if version > 3:
                break
            conn.executescript(script)
        conn.execute("PRAGMA user_version = 3")
        conn.executescript(_ROWS)
        conn.commit()


def _dump(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Return every row of every table, keyed by table and column name."""
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        tables = [
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {
            table: [
                dict(row)
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in tables
        }


def test_upgrade_from_version_three_keeps_every_row(tmp_db_path: Path) -> None:
    """Every table keeps its rows and values; only new, empty things appear."""
    _version_three(tmp_db_path)
    before = _dump(tmp_db_path)
    assert all(before.values()), "every table must start with at least one row"

    db.init_schema(str(tmp_db_path))
    db.init_schema(str(tmp_db_path))

    after = _dump(tmp_db_path)
    for table, rows in before.items():
        kept = [{key: row[key] for key in rows[0]} for row in after[table]]
        assert kept == rows, table
    assert [row["duration_ms"] for row in after["refresh_log"]] == [None, None]
    assert after["dataset_refresh"] == []
    assert after["stale_warnings"] == []
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        assert db.schema_version(conn) == 4


def test_upgrade_from_version_three_keeps_a_copy(tmp_db_path: Path) -> None:
    """The copy made before the upgrade holds the version 3 data."""
    _version_three(tmp_db_path)
    before = _dump(tmp_db_path)

    db.init_schema(str(tmp_db_path))

    copy = tmp_db_path.with_name(f"{tmp_db_path.name}.before-upgrade-from-v3")
    assert _dump(copy) == before
    with closing(sqlite3.connect(copy)) as conn:
        assert db.schema_version(conn) == 3
