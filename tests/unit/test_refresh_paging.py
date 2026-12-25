# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Rows that move between pages while a refresh is reading them.

The document service orders by last change and pages by offset, so a document
edited while the refresh is paging moves to the front: one row is read twice
and another not at all, although the row count still matches.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx

from app import scheduler

if TYPE_CHECKING:
    from pathlib import Path

_REQUEST = httpx.Request("GET", "http://llc-manager.test/api/v1/documents")


def _documents(count: int) -> list[dict[str, Any]]:
    return [
        {"id": f"d{number}", "title": f"Title {number}", "category": "LLCs"}
        for number in range(1, count + 1)
    ]


def _paging_client(rows: list[Any], *, edits: int) -> MagicMock:
    """Serve ``rows`` page by page, moving one to the front after page one.

    Args:
        rows (list[Any]): The backend's rows, in its current order.
        edits (int): How many times a page-one read is followed by an edit.

    Returns:
        MagicMock: A stand-in for ``httpx.Client``.
    """
    remaining = [edits]

    def get(_url: str, params: dict[str, int]) -> httpx.Response:
        page, size = params["page"], params["size"]
        batch = rows[(page - 1) * size : page * size]
        answer = httpx.Response(
            200, json={"items": batch, "total": len(rows)}, request=_REQUEST
        )
        if page == 1 and remaining[0]:
            remaining[0] -= 1
            # A row from the second page is edited and jumps to the front.
            rows.insert(0, rows.pop(size + remaining[0]))
        return answer

    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.get.side_effect = get
    return client


def _refresh(client: MagicMock) -> None:
    with patch("httpx.Client", return_value=client):
        scheduler.refresh_documents()


def _ids(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT id FROM documents")}


def _last_log(db_path: Path) -> tuple[str, str | None]:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT status, message FROM refresh_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return row[0], row[1]


def test_a_document_edited_while_paging_is_not_lost(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """The list is read again and every document is stored."""
    del portal_env
    client = _paging_client(_documents(150), edits=1)

    _refresh(client)

    assert _ids(tmp_db_path) == {row["id"] for row in _documents(150)}
    assert _last_log(tmp_db_path)[0] == "success"
    assert client.get.call_count == 4


def test_rows_that_keep_moving_keep_the_old_cache(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """A second shifted read fails the refresh rather than storing part of it."""
    del portal_env
    with closing(sqlite3.connect(tmp_db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO documents (id, name, category, fetched_at) "
            "VALUES ('old', 'Old title', 'LLCs', '2026-01-01T00:00:00+00:00')"
        )
    client = _paging_client(_documents(150), edits=2)

    _refresh(client)

    assert _ids(tmp_db_path) == {"old"}
    status, message = _last_log(tmp_db_path)
    assert status == "error"
    assert "partial" in (message or "")
    assert client.get.call_count == 4


def test_rows_without_an_id_are_not_mistaken_for_repeats(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """A malformed row is skipped by the writer, not read as a moved row."""
    del portal_env
    rows: list[Any] = [*_documents(148), {"title": "No id"}, "not an object"]
    client = _paging_client(rows, edits=0)

    _refresh(client)

    assert len(_ids(tmp_db_path)) == 148
    assert _last_log(tmp_db_path)[0] == "success"
    assert client.get.call_count == 2


def test_a_repeat_within_one_page_is_not_a_moved_row(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """One page cannot shift, so a repeated id there is left to the writer."""
    del portal_env
    rows = [*_documents(2), _documents(1)[0]]
    client = _paging_client(rows, edits=0)

    _refresh(client)

    assert _ids(tmp_db_path) == {"d1", "d2"}
    assert client.get.call_count == 1


def test_a_row_the_backend_always_repeats_does_not_block_the_refresh(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """Two reads agree, so nothing is moving and a new confidential flag lands.

    Refusing here would refuse every later refresh too, and a document that
    had just been marked confidential would stay visible to Viewers.
    """
    del portal_env
    rows = [{**row, "is_confidential": False} for row in _documents(120)]
    _refresh(_paging_client(list(rows), edits=0))
    changed = [{**rows[0], "is_confidential": True}, *rows[1:], rows[4]]
    client = _paging_client(changed, edits=0)

    _refresh(client)

    assert _last_log(tmp_db_path)[0] == "success"
    assert _ids(tmp_db_path) == {row["id"] for row in rows}
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        flags = dict(conn.execute("SELECT id, is_confidential FROM documents"))
    assert flags["d1"] == 1
    assert flags["d2"] == 0
    assert client.get.call_count == 4
