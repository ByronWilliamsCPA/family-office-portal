# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Entity status labels on the Entities list, entity detail and Home (A5).

Rows are seeded straight into the cache, as the refresh job would write them
from llc-manager PR #120's ``compliance`` object. Dates are relative to
today's date in the display zone (UTC in tests), so no test depends on a
fixed calendar date.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

from app.config import local_today

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

ERROR_MARKERS = ("Traceback", "Internal Server Error", "Exception", "jinja2")
STATUS_SPAN = re.compile(r'data-status="([a-z_]+)"[^>]*>([^<]+)<')


def _day(offset: int) -> str:
    return (local_today() + timedelta(days=offset)).isoformat()


def _seed(  # noqa: PLR0913  # one row, six facts; keyword-only extras
    path: Path,
    entity_id: str,
    name: str,
    *,
    status: str | None,
    next_date: str | None,
    fetched_hours_ago: int = 1,
) -> None:
    fetched = datetime.now(timezone.utc) - timedelta(hours=fetched_hours_ago)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO entities (id, name, type, state, status, next_date, "
            "compliance_status, fetched_at) VALUES (?, ?, 'llc', 'WY', 'active', "
            "?, ?, ?)",
            (entity_id, name, next_date, status, fetched.isoformat()),
        )


def _labels(html: str) -> list[tuple[str, str]]:
    return STATUS_SPAN.findall(html)


@pytest.fixture
def seeded(tmp_db_path: Path, portal_env: dict[str, str]) -> Path:
    """Entities in every state."""
    del portal_env
    _seed(
        tmp_db_path, "e-ok", "Green Holdings LLC", status="current", next_date=_day(200)
    )
    _seed(
        tmp_db_path,
        "e-soon",
        "Yellow Holdings LLC",
        status="due_soon",
        next_date=_day(60),
    )
    _seed(
        tmp_db_path, "e-late", "Red Holdings LLC", status="overdue", next_date=_day(-10)
    )
    _seed(tmp_db_path, "e-none", "Grey Holdings LLC", status="unknown", next_date=None)
    _seed(
        tmp_db_path,
        "e-new",
        "Mystery Holdings LLC",
        status="suspended",
        next_date=_day(5),
    )
    return tmp_db_path


async def test_list_shows_each_state_as_text(
    client: httpx.AsyncClient, seeded: Path
) -> None:
    """Every state has words, not just a colour, on the list page."""
    del seeded
    response = await client.get("/entities")
    assert response.status_code == 200
    assert sorted(_labels(response.text)) == sorted(
        [
            ("current", "Current"),
            ("due_soon", "Due within 60 days"),
            ("overdue", "Overdue"),
            ("no_date", "No upcoming date"),
            ("unavailable", "Not available"),
        ]
    )
    # Each label sits in the same row as its entity name.
    row = re.search(r"Yellow Holdings LLC.*?</li>", response.text, re.DOTALL)
    assert row is not None
    assert "Due within 60 days" in row.group(0)
    assert "Next date: " in row.group(0)


async def test_list_colours_match_the_states(
    client: httpx.AsyncClient, seeded: Path
) -> None:
    """Green, yellow and red are used for current, due soon and overdue."""
    del seeded
    html = (await client.get("/entities")).text
    for state, colour in (
        ("current", "green"),
        ("due_soon", "yellow"),
        ("overdue", "red"),
    ):
        tag = re.search(rf'<span class="[^"]*" data-status="{state}"', html)
        assert tag is not None
        assert f"bg-{colour}-100" in tag.group(0)
    assert "bg-green-100" not in re.search(
        r'<span class="[^"]*" data-status="no_date"', html
    ).group(0)  # type: ignore[union-attr]


async def test_exactly_sixty_days_ahead_is_due_within_sixty_days(
    client: httpx.AsyncClient, seeded: Path
) -> None:
    """The 60 day boundary: due_soon at today plus 60 keeps its label."""
    del seeded
    html = (await client.get("/entities/e-soon")).text
    assert "Due within 60 days" in html


async def test_detail_shows_compliance_and_next_date(
    client: httpx.AsyncClient, seeded: Path
) -> None:
    """The detail page has a Compliance row with words, beside the date."""
    del seeded
    html = (await client.get("/entities/e-late")).text
    assert "Compliance" in html
    assert _labels(html) == [("overdue", "Overdue")]
    assert "Next date" in html
    assert "Status</dt><dd>Active" in html


async def test_home_coming_up_shows_labels(
    client: httpx.AsyncClient, seeded: Path
) -> None:
    """Dated entities on Home carry their label; undated ones are not listed."""
    del seeded
    html = (await client.get("/")).text
    start = html.index('id="upcoming-heading"')
    section = html[start : html.index("</section>", start)]
    labels = dict(_labels(section))
    assert labels["overdue"] == "Overdue"
    assert labels["due_soon"] == "Due within 60 days"
    assert "Grey Holdings LLC" not in section


async def test_cache_that_aged_past_its_date_shows_overdue(
    client: httpx.AsyncClient, tmp_db_path: Path, portal_env: dict[str, str]
) -> None:
    """A cached 'current' whose date has passed is shown as overdue."""
    del portal_env
    _seed(
        tmp_db_path,
        "e-aged",
        "Aged LLC",
        status="current",
        next_date=_day(-1),
        fetched_hours_ago=30,
    )
    response = await client.get("/entities")
    assert ("overdue", "Overdue") in _labels(response.text)
    assert "This may be out of date." in response.text


# --------------------------------------------------------------------------- #
# Resilience: nothing reported, or garbled values
# --------------------------------------------------------------------------- #


async def test_without_compliance_pages_render_as_before(
    client: httpx.AsyncClient, tmp_db_path: Path, portal_env: dict[str, str]
) -> None:
    """No summary from llc-manager: no label anywhere, date shown only if known."""
    del portal_env
    _seed(tmp_db_path, "e1", "Plain LLC", status=None, next_date=None)
    _seed(tmp_db_path, "e2", "Dated LLC", status=None, next_date=_day(10))
    for path in ("/entities", "/entities/e1", "/entities/e2", "/"):
        response = await client.get(path)
        assert response.status_code == 200
        assert "data-status" not in response.text
        assert "Compliance" not in response.text
    listing = (await client.get("/entities")).text
    plain = re.search(r"Plain LLC.*?</li>", listing, re.DOTALL)
    assert plain is not None
    assert "Next date" not in plain.group(0)
    assert "Next date" in (await client.get("/entities/e2")).text


@pytest.mark.parametrize(
    ("status", "next_date"),
    [
        ("banana", "2026-12-01"),
        ("unrecognised", "not-a-date"),
        ("current", "31/12/2026 maybe"),
        ("", ""),
        ("DUE_SOON", "garbage"),
    ],
)
async def test_garbled_cached_values_never_break_a_page(
    client: httpx.AsyncClient,
    tmp_db_path: Path,
    portal_env: dict[str, str],
    status: str,
    next_date: str,
) -> None:
    """Odd cached status or date text gives a neutral label or none, never an error."""
    del portal_env
    _seed(tmp_db_path, "e1", "Odd LLC", status=status, next_date=next_date)
    for path in ("/entities", "/entities/e1", "/"):
        response = await client.get(path)
        assert response.status_code == 200
        assert not any(marker in response.text for marker in ERROR_MARKERS)
        assert "None" not in re.sub(r"<[^>]+>", " ", response.text).split()
    labels = _labels((await client.get("/entities")).text)
    assert all(state != "overdue" or text == "Overdue" for state, text in labels)
    if status == "banana":
        assert labels == [("unavailable", "Not available")]
