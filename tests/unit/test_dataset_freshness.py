# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""A successful refresh is fresh even when it rightly stored no rows.

The last coin may be sold, or no documents filed yet. The rows cannot say when
they were last checked, so each refresh records that itself.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app import cache, scheduler

if TYPE_CHECKING:
    from pathlib import Path

    from httpx import AsyncClient

_REQUEST = httpx.Request("GET", "http://backend.test/api")

# Job, the datasets it fills, the page that shows them, and an empty answer.
_EMPTY: list[tuple[str, tuple[str, ...], str, Any]] = [
    ("refresh_entities", ("entities",), "/entities", []),
    ("refresh_documents", ("documents",), "/documents", []),
    ("refresh_positions", ("positions",), "/finances", []),
    ("refresh_holdings", ("holdings", "performance"), "", {"holdings": []}),
]
_IDS = [row[0] for row in _EMPTY]


def _run(job: str, payload: Any, status: int = 200) -> None:  # noqa: ANN401
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.get.return_value = httpx.Response(status, json=payload, request=_REQUEST)
    with patch("httpx.Client", return_value=client):
        getattr(scheduler, job)()


@pytest.mark.parametrize(("job", "datasets", "page", "payload"), _EMPTY, ids=_IDS)
async def test_an_empty_refresh_counts_as_an_update(
    portal_env: dict[str, str],
    job: str,
    datasets: tuple[str, ...],
    page: str,
    payload: Any,  # noqa: ANN401
) -> None:
    """The dataset has a time and is not stale."""
    del portal_env, page
    before = datetime.now(timezone.utc)

    _run(job, payload)

    for dataset in datasets:
        updated = await cache.last_fetched_at(dataset)
        assert updated is not None
        assert updated >= before
        assert await cache.is_stale(dataset, cache.STALENESS_HOURS[dataset]) is False


@pytest.mark.parametrize(
    ("job", "datasets", "page", "payload"), _EMPTY[:3], ids=_IDS[:3]
)
async def test_the_page_shows_when_it_was_checked(
    client: AsyncClient,
    job: str,
    datasets: tuple[str, ...],
    page: str,
    payload: Any,  # noqa: ANN401
) -> None:
    """An empty section says when it was updated, not "Not updated yet"."""
    del datasets
    _run(job, payload)

    async with client as ac:
        html = (await ac.get(page)).text

    if page == "/finances":
        html = html.split("Digital currency</h2>", 1)[1]
    assert "Last updated" in html
    assert "Not updated yet" not in html
    assert "out of date" not in html


@pytest.mark.parametrize("job", ["refresh_entities", "refresh_positions"])
async def test_a_failed_refresh_does_not_move_the_time(
    portal_env: dict[str, str], job: str
) -> None:
    """Only a stored refresh counts."""
    del portal_env
    dataset = job.removeprefix("refresh_")
    _run(job, [])
    first = await cache.last_fetched_at(dataset)

    _run(job, {"detail": "down"}, status=503)

    assert await cache.last_fetched_at(dataset) == first


async def test_a_write_that_fails_does_not_move_the_time(
    portal_env: dict[str, str],
) -> None:
    """The time is stored in the same transaction as the rows."""
    del portal_env
    _run("refresh_entities", [])
    first = await cache.last_fetched_at("entities")

    # Two rows with one id break the primary key part way through the write.
    _run("refresh_entities", [{"id": "e1", "name": "A"}, {"id": "e1", "name": "B"}])

    assert await cache.last_fetched_at("entities") == first


async def test_rows_cached_before_the_upgrade_keep_their_time(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """With no record yet, the newest row still says how old the data is."""
    del portal_env
    stamp = datetime.now(timezone.utc) - timedelta(hours=40)
    with closing(sqlite3.connect(tmp_db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO entities (id, name, fetched_at) VALUES ('e1', 'A', ?)",
            (stamp.isoformat(),),
        )

    assert await cache.last_fetched_at("entities") == stamp
    assert await cache.is_stale("entities", cache.STALENESS_HOURS["entities"])


async def test_an_old_record_is_stale(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """A dataset last checked long ago is out of date, rows or no rows."""
    del portal_env
    _run("refresh_positions", [])
    with closing(sqlite3.connect(tmp_db_path)) as conn, conn:
        conn.execute(
            "UPDATE dataset_refresh SET refreshed_at = ? WHERE dataset = 'positions'",
            ((datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),),
        )

    assert await cache.is_stale("positions", cache.STALENESS_HOURS["positions"])
