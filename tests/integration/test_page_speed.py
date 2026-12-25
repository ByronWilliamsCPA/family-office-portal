# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Each page is built from the cache well inside the one second target.

The tech spec allows one second for a page and for a list of 500 documents.
These tests hold the server's part of that with a full cache. They exist to
catch a change that makes a page many times slower, not to measure it: the
pages take a small fraction of the limit, and the best of three tries is used
so that a busy machine does not fail them.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

LIMIT_SECONDS = 1.0
FETCHED = "2026-12-01T00:00:00+00:00"


@pytest.fixture
def full_cache(tmp_db_path: Path, portal_env: dict[str, str]) -> None:
    """Fill the cache with 500 documents and 90 days of 60 accounts."""
    assert portal_env
    # Relative to today: the pages show only the last 90 days.
    start = datetime.now(timezone.utc).date() - timedelta(days=89)
    with sqlite3.connect(tmp_db_path) as conn:
        conn.executemany(
            "INSERT INTO entities (id, name, type, fetched_at) VALUES (?, ?, ?, ?)",
            [(f"e{n}", f"Example Company {n}", "llc", FETCHED) for n in range(40)],
        )
        conn.executemany(
            "INSERT INTO documents (id, name, category, entity_id, document_date, "
            "is_confidential, fetched_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
            [
                (
                    f"d{n}",
                    f"Example Document {n}.pdf",
                    ("Legal", "Tax Returns", "Other")[n % 3],
                    f"e{n % 40}",
                    "2026-03-25",
                    FETCHED,
                )
                for n in range(500)
            ],
        )
        conn.executemany(
            "INSERT INTO account_balances (account_id, account_name, entity_id, "
            "category, source, value_cents, as_of, fetched_at) "
            "VALUES (?, ?, ?, 'Investments', 'example', 100000, '2026-12-01', ?)",
            [
                (f"a{n}", f"Example Account {n}", f"e{n % 40}", FETCHED)
                for n in range(60)
            ],
        )
        conn.executemany(
            "INSERT INTO balances_daily (date, account_id, entity_id, category, "
            "value_cents, as_of) VALUES (?, ?, ?, 'Investments', 100000, ?)",
            [
                (day, f"a{n}", f"e{n % 40}", day)
                for offset in range(90)
                for day in [(start + timedelta(days=offset)).isoformat()]
                for n in range(60)
            ],
        )


@pytest.mark.usefixtures("full_cache")
@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/documents",
        "/documents?view=entity",
        "/documents?q=Document",
        "/finances",
        "/portfolio",
        "/entities",
        "/entities/e1",
        "/admin/manual-marks",
    ],
)
async def test_page_is_built_within_a_second(
    client: httpx.AsyncClient, admin_headers: dict[str, str], path: str
) -> None:
    """The best of three requests is under the limit."""
    timings: list[float] = []
    async with client as ac:
        for _ in range(3):
            started = time.perf_counter()
            response = await ac.get(path, headers=admin_headers)
            timings.append(time.perf_counter() - started)
            assert response.status_code == 200
    if path in ("/", "/finances"):
        assert "Total by day" in response.text, "the history was not on the page"
    assert min(timings) < LIMIT_SECONDS, timings
