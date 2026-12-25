# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Every failed refresh leaves a record, and one bad entity stops only itself."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from structlog.testing import capture_logs

from app import scheduler

if TYPE_CHECKING:
    from pathlib import Path

_REQUEST = httpx.Request("GET", "http://llc-manager.test/api/v1/entities")

_GOOD = {"id": "e1", "name": "Alpha LLC"}


def _answering(payload: Any) -> MagicMock:  # noqa: ANN401
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.get.return_value = httpx.Response(200, json=payload, request=_REQUEST)
    return client


def _refresh_entities(payload: Any) -> object:  # noqa: ANN401
    with patch("httpx.Client", return_value=_answering(payload)):
        return scheduler.refresh_entities()


def _rows(db_path: Path, query: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(query).fetchall()


def _log(db_path: Path) -> list[tuple[Any, ...]]:
    return _rows(db_path, "SELECT service, status, message FROM refresh_log")


def _seed_entity(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO entities (id, name, fetched_at) "
            "VALUES ('old', 'Old LLC', '2026-01-01T00:00:00+00:00')"
        )


# --------------------------------------------------------------------------- #
# Nothing escapes a refresh without a record
# --------------------------------------------------------------------------- #


def test_a_mistyped_backend_port_is_recorded(
    portal_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_db_path: Path
) -> None:
    """``httpx.InvalidURL`` is not an ``HTTPError``; it is still recorded."""
    del portal_env
    monkeypatch.setenv("BACKEND_LLC_MANAGER_URL", "http://llc-manager:80a0")

    assert scheduler.refresh_entities() is scheduler.RefreshOutcome.NOT_REFRESHED

    assert _log(tmp_db_path) == [("llc-manager", "error", "InvalidURL")]


def test_an_unexpected_error_while_fetching_is_recorded_by_type_only(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """The text of an unforeseen error may hold anything, so none of it is kept."""
    del portal_env
    client = _answering([])
    client.get.side_effect = RuntimeError("made-up private text")

    with patch("httpx.Client", return_value=client), capture_logs() as logs:
        scheduler.refresh_entities()

    assert _log(tmp_db_path) == [("llc-manager", "error", "RuntimeError")]
    assert "private" not in str(logs)


def test_an_unexpected_error_while_writing_is_recorded_by_type_only(
    portal_env: dict[str, str], tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write is rolled back and recorded the same way."""
    del portal_env
    _seed_entity(tmp_db_path)

    def broken(conn: sqlite3.Connection, *_args: object) -> int:
        conn.execute("DELETE FROM entities")
        msg = "made-up private text"
        raise AttributeError(msg)

    monkeypatch.setattr("app.scheduler._write_entities", broken)

    with capture_logs() as logs:
        outcome = _refresh_entities([_GOOD])

    assert outcome is scheduler.RefreshOutcome.NOT_REFRESHED
    assert _log(tmp_db_path) == [("llc-manager", "error", "AttributeError")]
    assert _rows(tmp_db_path, "SELECT id FROM entities") == [("old",)]
    assert "private" not in str(logs)


def test_an_unsendable_key_is_not_quoted_in_the_record(
    portal_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_db_path: Path
) -> None:
    """The encoding error would name a character of the key."""
    del portal_env
    monkeypatch.setenv("BACKEND_XERO_CRYPTO_API_KEY", "made-up-k\u00e9y")

    scheduler.refresh_positions()

    assert _log(tmp_db_path) == [("xero_crypto", "error", "UnicodeEncodeError")]


# --------------------------------------------------------------------------- #
# One malformed entity is skipped, not fatal
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bad",
    [
        "not an object",
        None,
        {"name": "No id"},
        {"id": "", "name": "Blank id"},
        {"id": True, "name": "Boolean id"},
        {"id": "e2"},
        {"id": "e2", "name": "   "},
        {"id": "e2", "name": {"first": "Odd"}},
    ],
    ids=[
        "string",
        "null",
        "no id",
        "blank id",
        "boolean id",
        "no name",
        "blank name",
        "object name",
    ],
)
@pytest.mark.parametrize("paged", [False, True], ids=["list", "paged"])
def test_a_malformed_entity_is_skipped_and_counted(
    portal_env: dict[str, str],
    tmp_db_path: Path,
    bad: object,
    paged: bool,  # noqa: FBT001  # pytest parameter
) -> None:
    """The other entities still update; only a count is logged."""
    del portal_env
    _seed_entity(tmp_db_path)
    items = [_GOOD, bad, {"id": 3, "legal_name": "Legal Name LLC"}]

    with capture_logs() as logs:
        _refresh_entities({"items": items, "total": 3} if paged else items)

    assert _rows(tmp_db_path, "SELECT id, name FROM entities ORDER BY id") == [
        ("3", "Legal Name LLC"),
        ("e1", "Alpha LLC"),
    ]
    assert _rows(tmp_db_path, "SELECT status, rows FROM refresh_log") == [
        ("success", 2)
    ]
    (skipped,) = [e for e in logs if e["event"] == "entities_skipped"]
    assert skipped["count"] == 1
    assert "Alpha" not in str(logs)


def test_an_answer_with_no_usable_entity_keeps_the_old_ones(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """A renamed field must not empty the list and call it a success."""
    del portal_env
    _seed_entity(tmp_db_path)

    _refresh_entities([{"id": "e1", "display_name": "A"}, {"id": "e2"}])

    assert _rows(tmp_db_path, "SELECT id FROM entities") == [("old",)]
    ((status, message),) = _rows(tmp_db_path, "SELECT status, message FROM refresh_log")
    assert status == "error"
    assert "No usable entity" in message


def test_an_answer_with_no_usable_document_keeps_the_old_ones(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """A renamed field must not empty the list and call it up to date."""
    del portal_env
    with closing(sqlite3.connect(tmp_db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO documents (id, name, category, fetched_at) "
            "VALUES ('old', 'Old title', 'LLCs', '2026-01-01T00:00:00+00:00')"
        )
    items = [{"id": "d1", "name": "T1"}, {"id": "d2", "name": "T2"}]

    with patch("httpx.Client", return_value=_answering({"items": items, "total": 2})):
        scheduler.refresh_documents()

    assert _rows(tmp_db_path, "SELECT id FROM documents") == [("old",)]
    ((status, message),) = _rows(tmp_db_path, "SELECT status, message FROM refresh_log")
    assert status == "error"
    assert "No usable document" in message
    assert _rows(tmp_db_path, "SELECT dataset FROM dataset_refresh") == []


def test_the_record_is_written_under_the_write_lock(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """A log row is a write like any other, and there is one writer at a time."""
    del portal_env
    held: list[bool] = []
    real = scheduler.connect_sync

    def spy(path: str) -> sqlite3.Connection:
        held.append(scheduler._WRITE_LOCK.locked())  # noqa: SLF001
        return real(path)

    with patch("app.scheduler.connect_sync", side_effect=spy):
        _refresh_entities("not a list")  # fails, so only the record is written

    assert held == [True]
    assert [row[1] for row in _log(tmp_db_path)] == ["error"]
