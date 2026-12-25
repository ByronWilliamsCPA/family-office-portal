# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""What Home, Finances and Entities claim must match what the portal knows.

Everything is made up. Rows are seeded straight into the cache, as the refresh
and intake jobs would write them, and dates are relative to today's date in
the display zone (UTC in tests).
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

from app.config import local_today
from app.templating import friendly_date
from tests.unit.chat_fakes import connect_search, random_key, write_instructions

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

NOTHING_DUE = "Nothing is due soon."
CANNOT_TELL = "No due dates are on file, so this page cannot tell you what is due."
# For when a date or a flag is on file for something Coming up does not list.
CANNOT_TELL_PLAIN = "This page cannot tell you what is due."
NOT_INCLUDED = "The home, vehicles, and loans are not included yet."
OUT_OF_DATE = "This may be out of date."
ACCOUNTS_CHANGED = "The list of accounts changed"
ASK_LINK = 'href="#chat-heading"'


def _day(offset: int) -> str:
    return (local_today() + timedelta(days=offset)).isoformat()


def _entity(  # noqa: PLR0913  # one row; every fact after the name is optional
    path: Path,
    name: str,
    *,
    compliance: str | None = None,
    next_date: str | None = None,
    kind: str | None = "llc",
    status: str | None = "active",
    agent: str | None = None,
    hours_ago: int = 1,
) -> str:
    """Store one entity and return its id, which is made from the name."""
    entity_id = name.lower().replace(" ", "-")
    fetched = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO entities (id, name, type, agent, status, next_date, "
            "compliance_status, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entity_id,
                name,
                kind,
                agent,
                status,
                next_date,
                compliance,
                fetched.isoformat(),
            ),
        )
    return entity_id


def _document(path: Path, name: str, entity_id: str, *, hours_ago: int = 1) -> None:
    fetched = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO documents (id, name, category, entity_id, added_at, "
            "fetched_at) VALUES (?, ?, 'Legal', ?, '2026-01-01', ?)",
            (name, name, entity_id, fetched.isoformat()),
        )


def _account(path: Path, account_id: str, owner: str | None) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO account_balances (account_id, account_name, entity_id, "
            "category, source, value_cents, as_of, fetched_at) VALUES "
            "(?, 'Example Account', ?, 'Cash', 'xero_bank', 500000, ?, ?)",
            (account_id, owner, _day(0), datetime.now(timezone.utc).isoformat()),
        )


def _history(
    path: Path, days_ago: int, *accounts: str, currency: str = "USD", cents: int = 100
) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO balances_daily (date, account_id, entity_id, category, "
            "value_cents, as_of, currency) VALUES (?, ?, NULL, 'Cash', ?, ?, ?)",
            [
                (_day(-days_ago), account, cents, _day(-days_ago), currency)
                for account in accounts
            ],
        )


async def _html(client: httpx.AsyncClient, path: str) -> str:
    response = await client.get(path)
    assert response.status_code == 200, path
    return response.text


def _section(html: str, heading_id: str) -> str:
    """Return the HTML from a heading to the end of its section."""
    start = html.index(f'id="{heading_id}"')
    return html[start : html.index("</section>", start)]


def _words(html: str) -> str:
    """Return the visible words with single spaces."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


@pytest.fixture
def db(tmp_db_path: Path, portal_env: dict[str, str]) -> Path:
    """Return the cache file once the schema exists."""
    del portal_env
    return tmp_db_path


# --------------------------------------------------------------------------- #
# Coming up: the sentence matches what is known
# --------------------------------------------------------------------------- #


async def test_never_fetched_does_not_claim_nothing_is_due(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Before the first refresh Home says it cannot tell, and why."""
    del db
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE not in section
    assert CANNOT_TELL in section
    assert "Not updated yet" in section


@pytest.mark.parametrize("compliance", [None, "unknown", "unrecognised", "suspended"])
async def test_entities_without_dates_do_not_claim_nothing_is_due(
    client: httpx.AsyncClient, db: Path, compliance: str | None
) -> None:
    """Entities with no date and no usable status are not good news."""
    _entity(db, "Example Oak LLC", compliance=compliance)
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE not in section
    assert CANNOT_TELL in section
    assert "Last updated" in section


async def test_all_current_and_fresh_says_nothing_is_due_soon(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Every entity reported current: the reassurance and the dates both show."""
    _entity(db, "Example Oak LLC", compliance="current", next_date=_day(200))
    _entity(db, "Example Elm LLC", compliance="current", next_date=_day(100))
    # Neither of these is a filing the family still has to make.
    _entity(db, "Example Closed LLC", compliance="unknown", status="inactive")
    _entity(db, "Example Person", kind="individual")
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE in section
    assert CANNOT_TELL not in section
    assert section.index("Example Elm LLC") < section.index("Example Oak LLC")
    assert "Example Closed LLC" not in section


@pytest.mark.parametrize(
    ("compliance", "offset"),
    [(None, 10), ("due_soon", 10), ("overdue", -10), ("suspended", 10), (None, None)],
)
async def test_one_entity_that_is_not_current_removes_the_reassurance(
    client: httpx.AsyncClient, db: Path, compliance: str | None, offset: int | None
) -> None:
    """One entity that is due, overdue or not reported is enough to stay quiet."""
    _entity(db, "Example Oak LLC", compliance="current", next_date=_day(200))
    _entity(
        db,
        "Example Elm LLC",
        compliance=compliance,
        next_date=None if offset is None else _day(offset),
    )
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE not in section
    assert "Example Oak LLC" in section


@pytest.mark.parametrize(
    ("compliance", "offset"),
    [
        ("overdue", -20),
        ("overdue", None),
        ("due_soon", 10),
        ("due_soon", None),
        (None, 10),
    ],
)
async def test_a_person_with_something_waiting_removes_the_reassurance(
    client: httpx.AsyncClient, db: Path, compliance: str | None, offset: int | None
) -> None:
    """A person is not listed, but their own date still counts against it."""
    _entity(db, "Example Oak LLC", compliance="current", next_date=_day(200))
    _entity(
        db,
        "Example Relative",
        kind="individual",
        compliance=compliance,
        next_date=None if offset is None else _day(offset),
    )
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE not in section
    assert "Example Relative" not in section
    assert "Example Oak LLC" in section


async def test_a_person_who_is_current_keeps_the_reassurance(
    client: httpx.AsyncClient, db: Path
) -> None:
    """A date far enough off is no reason to stay quiet."""
    _entity(db, "Example Oak LLC", compliance="current", next_date=_day(200))
    _entity(
        db,
        "Example Relative",
        kind="individual",
        compliance="current",
        next_date=_day(300),
    )
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE in section
    assert "Example Relative" not in section


@pytest.mark.parametrize(
    ("kind", "status"), [("individual", "active"), ("llc", "inactive")]
)
async def test_a_date_that_is_not_listed_is_not_called_missing(
    client: httpx.AsyncClient, db: Path, kind: str, status: str
) -> None:
    """With only a person or a closed entity dated, "no dates on file" is false."""
    _entity(
        db,
        "Example Dated",
        kind=kind,
        status=status,
        compliance="current",
        next_date=_day(10),
    )
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE not in section
    assert CANNOT_TELL not in section
    assert CANNOT_TELL_PLAIN in section
    assert "Example Dated" not in section


@pytest.mark.parametrize("compliance", ["current", "unknown", None])
async def test_closed_entities_are_not_coming_up(
    client: httpx.AsyncClient, db: Path, compliance: str | None
) -> None:
    """A closed entity's old date neither takes a place nor stops the good news."""
    for number in range(5):
        _entity(
            db,
            f"Example Closed{number} LLC",
            compliance=compliance,
            next_date=_day(100 + number),
            status="inactive",
        )
    _entity(db, "Example Oak LLC", compliance="current", next_date=_day(200))
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert re.findall(r"Example \w+ LLC", section) == ["Example Oak LLC"]
    assert NOTHING_DUE in section
    assert 'href="/entities"' not in section


async def test_a_closed_entity_that_still_owes_a_filing_is_coming_up(
    client: httpx.AsyncClient, db: Path
) -> None:
    """A final filing is still owed, so it stays listed under its own label."""
    _entity(db, "Example Oak LLC", compliance="current", next_date=_day(200))
    _entity(db, "Example Closed LLC", compliance="overdue", status="inactive")
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert "Example Closed LLC" in section
    assert "Overdue" in section
    assert "Inactive" not in section
    assert NOTHING_DUE not in section


async def test_old_data_removes_the_reassurance(
    client: httpx.AsyncClient, db: Path
) -> None:
    """A status last checked days ago does not say what is due now."""
    _entity(
        db,
        "Example Oak LLC",
        compliance="current",
        next_date=_day(20),
        hours_ago=24 * 45,
    )
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert NOTHING_DUE not in section
    assert "Example Oak LLC" in section
    assert OUT_OF_DATE in section


async def test_overdue_without_a_date_is_listed_first(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Overdue comes first even with no date, then the dates in order."""
    _entity(db, "Example Ash LLC", compliance="due_soon", next_date=_day(5))
    _entity(db, "Example Birch LLC", compliance="due_soon")
    _entity(db, "Example Cedar LLC", compliance="overdue", next_date=_day(-3))
    _entity(db, "Example Zelkova LLC", compliance="overdue")
    _entity(db, "Example Quiet LLC", compliance="unknown")
    section = _section(await _html(client, "/"), "upcoming-heading")
    names = re.findall(r"Example (\w+) LLC", section)
    assert names == ["Zelkova", "Cedar", "Birch", "Ash"]
    first = section[: section.index("Cedar")]
    assert "Overdue" in first
    assert "No date on file" in first
    assert NOTHING_DUE not in section
    assert CANNOT_TELL not in section


async def test_a_long_list_says_how_many_more_there_are(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Five entries show; the rest are counted and linked, never dropped."""
    for number in range(8):
        _entity(
            db,
            f"Example Number{number} LLC",
            compliance="due_soon",
            next_date=_day(number + 1),
        )
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert len(re.findall(r"Example Number\d LLC", section)) == 5
    link = re.search(r'<a[^>]*href="/entities"[^>]*>([^<]+)</a>', section)
    assert link is not None
    assert link.group(1) == "See 3 more on the Entities page"


async def test_a_short_list_has_no_more_link(
    client: httpx.AsyncClient, db: Path
) -> None:
    """With everything shown there is nothing more to offer."""
    _entity(db, "Example Oak LLC", compliance="due_soon", next_date=_day(5))
    section = _section(await _html(client, "/"), "upcoming-heading")
    assert 'href="/entities"' not in section


# --------------------------------------------------------------------------- #
# Freshness on every list
# --------------------------------------------------------------------------- #


async def test_home_lists_always_say_when_they_were_updated(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Each list has its own label, and only the old one is marked."""
    entity_id = _entity(db, "Example Oak LLC", next_date=_day(5), hours_ago=30)
    _document(db, "Example Will.pdf", entity_id, hours_ago=1)
    html = await _html(client, "/")
    upcoming = _section(html, "upcoming-heading")
    recent = _section(html, "recent-heading")
    assert "Last updated" in upcoming
    assert OUT_OF_DATE in upcoming
    assert "Last updated" in recent
    assert OUT_OF_DATE not in recent


async def test_entity_page_says_when_each_part_was_updated(
    client: httpx.AsyncClient, db: Path
) -> None:
    """The details and the document list each carry their own label."""
    entity_id = _entity(db, "Example Oak LLC", hours_ago=1)
    _document(db, "Example Will.pdf", entity_id, hours_ago=24 * 9)
    html = await _html(client, f"/entities/{entity_id}")
    details, documents = html.split("Documents</h2>")
    assert "Last updated" in details
    assert OUT_OF_DATE not in details
    assert "Last updated" in documents
    assert OUT_OF_DATE in documents


async def test_a_backend_that_is_not_connected_gets_no_freshness_line(
    client: httpx.AsyncClient, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Not connected yet" is the whole story; "not updated yet" adds nothing."""
    del db
    monkeypatch.delenv("BACKEND_LLC_MANAGER_URL")
    html = await _html(client, "/")
    for heading in ("upcoming-heading", "recent-heading"):
        section = _section(html, heading)
        assert "Not connected yet" in section
        assert "Not updated yet" not in section
        assert CANNOT_TELL not in section


# --------------------------------------------------------------------------- #
# People, closed entities and the registered agent
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("kind", ["individual", "Household"])
async def test_people_are_left_out_of_entity_lists_only(
    client: httpx.AsyncClient, db: Path, kind: str
) -> None:
    """People stay owners, document holders and pages, but not list entries."""
    person = _entity(
        db, "Example Relative", kind=kind, compliance="overdue", next_date=_day(-1)
    )
    _entity(db, "Example Oak LLC", kind=None)
    _account(db, "xero:a", person)
    _document(db, "Example Passport.pdf", person)

    listing = await _html(client, "/entities")
    assert "Example Relative" not in listing
    assert "Example Oak LLC" in listing
    home = await _html(client, "/")
    assert "Example Relative" not in _section(home, "upcoming-heading")
    assert "Example Relative" in _section(home, "held-heading")
    assert "Example Relative" in await _html(client, "/documents?view=entity")
    assert "Example Passport.pdf" in await _html(client, f"/entities/{person}")


async def test_only_people_reads_as_an_empty_list(
    client: httpx.AsyncClient, db: Path
) -> None:
    """A cache holding only people has no entity to list."""
    _entity(db, "Example Relative", kind="individual")
    assert "No entities to show yet." in await _html(client, "/entities")


async def test_closed_entity_reads_inactive_on_the_list(
    client: httpx.AsyncClient, db: Path
) -> None:
    """A closed LLC does not look like a live one with missing paperwork."""
    closed = _entity(db, "Example Closed LLC", compliance="unknown", status="inactive")
    _entity(db, "Example Filed LLC", compliance="unknown")
    listing = await _html(client, "/entities")
    row = re.search(r"Example Closed LLC.*?</li>", listing, re.DOTALL)
    assert row is not None
    assert _words(row.group(0)) == "Example Closed LLC Inactive"
    assert "No upcoming date" in listing
    assert "No date on file" not in listing
    # The page already has a Status row that says so once.
    detail = _words(await _html(client, f"/entities/{closed}"))
    assert detail.count("Inactive") == 1
    assert "Compliance" not in detail


async def test_registered_agent_shows_only_when_known(
    client: httpx.AsyncClient, db: Path
) -> None:
    """The entity page names the registered agent once one is stored."""
    known = _entity(db, "Example Oak LLC", agent="Example Agents Inc")
    unknown = _entity(db, "Example Elm LLC")
    html = await _html(client, f"/entities/{known}")
    assert "Registered agent" in html
    assert "Example Agents Inc" in html
    assert "Registered agent" not in await _html(client, f"/entities/{unknown}")


# --------------------------------------------------------------------------- #
# The account total and its history
# --------------------------------------------------------------------------- #


async def test_total_has_one_name_and_one_note_on_both_pages(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Home and Finances name the figure alike and both say what is left out."""
    _account(db, "xero:a", None)
    for path, heading in (("/", "totals-heading"), ("/finances", "nw-heading")):
        section = _section(await _html(client, path), heading)
        assert "Total of our accounts" in section, path
        assert "$5,000" in section, path
        assert NOT_INCLUDED in section, path


@pytest.mark.parametrize("path", ["/", "/finances"])
async def test_trend_says_when_the_list_of_accounts_changed(
    client: httpx.AsyncClient, db: Path, path: str
) -> None:
    """A jump from a newly connected account comes with a plain sentence."""
    _history(db, 3, "pp:a")
    _history(db, 2, "pp:a")
    _history(db, 1, "pp:a", "xero:b")
    _history(db, 0, "pp:a", "xero:b")
    section = _words(_section(await _html(client, path), "trend-heading"))
    changed = friendly_date(_day(-1))
    assert (
        f"The list of accounts changed on {changed}, so totals before and after "
        "that day do not cover the same accounts." in section
    )


async def test_trend_counts_several_account_changes(
    client: httpx.AsyncClient, db: Path
) -> None:
    """Several changes give a count and the latest day, not a list of dates."""
    _history(db, 30, "pp:a")
    _history(db, 20, "pp:a", "xero:b")
    _history(db, 10, "xero:b")
    section = _words(_section(await _html(client, "/finances"), "trend-heading"))
    changed = friendly_date(_day(-10))
    assert (
        f"The list of accounts changed 2 times, most recently on {changed}, so "
        "totals before and after those days do not cover the same accounts." in section
    )


async def test_trend_has_no_note_while_the_accounts_stay_the_same(
    client: httpx.AsyncClient, db: Path
) -> None:
    """A change in value alone, or in a currency left out, needs no sentence."""
    _history(db, 2, "pp:a", cents=100)
    _history(db, 1, "pp:a", cents=900_000)
    _history(db, 1, "pp:euro", currency="EUR")
    assert ACCOUNTS_CHANGED not in await _html(client, "/finances")


# --------------------------------------------------------------------------- #
# Home: what comes first
# --------------------------------------------------------------------------- #


async def test_home_sections_are_in_order_of_importance(
    client: httpx.AsyncClient, db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Money and deadlines first, then documents, questions and the details."""
    connect_search(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "http://chat.test")
    monkeypatch.setenv("LLM_API_KEY", random_key())
    monkeypatch.setenv("CHAT_INSTRUCTIONS_PATH", str(write_instructions(tmp_path)))
    _account(db, "xero:a", None)
    _history(db, 1, "xero:a")
    html = await _html(client, "/")
    headings = re.findall(r'<h2 id="([a-z]+)-heading"', html)
    assert headings == [
        "totals",
        "upcoming",
        "recent",
        "chat",
        "held",
        "trend",
        "sources",
    ]
    assert html.index(ASK_LINK) < html.index('id="totals-heading"')


async def test_ask_link_shows_only_when_a_question_can_be_asked(
    client: httpx.AsyncClient, db: Path, viewer_headers: dict[str, str]
) -> None:
    """No link when the panel is hidden, or cannot answer yet."""
    del db
    admin = await _html(client, "/")
    assert "Answers to questions will appear here" in admin
    assert ASK_LINK not in admin
    viewer = await client.get("/", headers=viewer_headers)
    assert "chat-heading" not in viewer.text
