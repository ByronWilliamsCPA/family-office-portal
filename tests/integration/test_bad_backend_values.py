# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""One unreadable date or amount from a backend never costs a whole page.

Each test runs the real refresh job with one bad value next to good ones, then
opens the page that lists them.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from structlog.testing import capture_logs

from app import scheduler
from app.templating import money

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

BAD_AMOUNTS: list[Any] = ["N/A", "", "1,234", {"amount": 5}, [1], True, "NaN", "1e999x"]


def _refresh(job: Callable[[], None], payload: Any) -> list[dict[str, Any]]:  # noqa: ANN401  # JSON of any shape
    response = MagicMock(spec=httpx.Response)
    response.status_code = 200
    response.json.return_value = payload
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.get.return_value = response
    with patch("httpx.Client", return_value=client), capture_logs() as logs:
        job()
    return [dict(entry) for entry in logs]


@pytest.mark.parametrize("bad", BAD_AMOUNTS)
async def test_a_bad_coin_value_leaves_finances_readable(
    client: httpx.AsyncClient, viewer_headers: dict[str, str], bad: object
) -> None:
    """The other coins keep their values and the bad one says so."""
    logs = _refresh(
        scheduler.refresh_positions,
        {
            "items": [
                {"id": "p1", "asset": "BTC", "quantity": 1, "usd_value": 60000},
                {"id": "p2", "asset": "ETH", "quantity": 2, "usd_value": bad},
            ],
            "total": 2,
        },
    )
    async with client as ac:
        response = await ac.get("/finances", headers=viewer_headers)
    assert response.status_code == 200
    assert "$60,000" in response.text
    assert "ETH" in response.text
    assert "Not available" in response.text
    dropped = [e for e in logs if e["event"] == "refresh_value_unreadable"]
    assert [e["field"] for e in dropped] == ["usd_value"]
    assert "N/A" not in str(dropped)


async def test_a_bad_holding_value_leaves_portfolio_readable(
    client: httpx.AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """A holding with an unreadable value is listed as not available."""
    _refresh(
        scheduler.refresh_holdings,
        {
            "holdings": [
                {"id": "h1", "security_name": "Fund A", "current_value": "2500.40"},
                {"id": "h2", "security_name": "Fund B", "current_value": "pending"},
            ],
            "performance": [{"date": "2026-12-01", "total_value": {}}],
        },
    )
    async with client as ac:
        response = await ac.get("/portfolio", headers=viewer_headers)
    assert response.status_code == 200
    assert "$2,500" in response.text
    assert "Fund B" in response.text
    assert "Not available" in response.text


async def test_a_bad_document_date_is_stored_as_missing(
    client: httpx.AsyncClient, viewer_headers: dict[str, str], tmp_db_path: Path
) -> None:
    """A readable date is stored as a plain date and a bad one is left out."""
    _refresh(
        scheduler.refresh_documents,
        {
            "items": [
                {
                    "id": "d1",
                    "title": "Lease.pdf",
                    "document_date": "2026-03-25T00:00:00Z",
                    "is_confidential": False,
                },
                {
                    "id": "d2",
                    "title": "Deed.pdf",
                    "document_date": "last spring",
                    "is_confidential": False,
                },
            ],
            "total": 2,
        },
    )
    with sqlite3.connect(tmp_db_path) as conn:
        stored = dict(conn.execute("SELECT id, document_date FROM documents"))
    assert stored == {"d1": "2026-03-25", "d2": None}
    async with client as ac:
        response = await ac.get("/documents", headers=viewer_headers)
    assert response.status_code == 200
    assert "March 25, 2026" in response.text
    assert "Deed.pdf" in response.text


@pytest.mark.parametrize("value", ["N/A", "", "inf", "nan", "1,234"])
def test_money_never_raises_on_text(value: str) -> None:
    """A value already in the cache cannot break a page either."""
    assert money(value) == "Not available"
