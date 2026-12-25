# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Unit tests for ``app.entity_status``: the llc-manager to portal mapping.

These pin the vocabulary the portal expects from llc-manager PR #120
(``compliance.next_due_date``, ``compliance.status`` and
``compliance.registered_agent_name``), the labels, and the date boundaries.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
from freezegun import freeze_time

from app import entity_status as es

TODAY = date(2026, 12, 12)


def _iso(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


# --------------------------------------------------------------------------- #
# parse_compliance
# --------------------------------------------------------------------------- #


def test_parse_reads_the_issue_120_shape() -> None:
    """The nested compliance object is read with llc-manager's field names."""
    item = {
        "compliance": {
            "next_due_date": "2027-04-01",
            "status": "Due_Soon ",
            "registered_agent_name": " Example Registered Agents Inc ",
        }
    }
    parsed = es.parse_compliance(item)
    assert parsed == es.ComplianceSummary(
        status="due_soon", next_date="2027-04-01", agent="Example Registered Agents Inc"
    )


@pytest.mark.parametrize(
    "item",
    [
        {},
        {"compliance": None},
        {"compliance": "overdue"},
        {"compliance": ["overdue"]},
        {"compliance": 5},
    ],
)
def test_parse_without_a_usable_summary_gives_no_status(item: dict[str, Any]) -> None:
    """No summary (today's llc-manager) means no status, date or agent."""
    assert es.parse_compliance(item) == es.ComplianceSummary(None, None, None)


def test_parse_keeps_a_top_level_next_date_when_there_is_no_summary() -> None:
    """The earlier top-level ``next_date`` contract still works."""
    parsed = es.parse_compliance({"next_date": "2026-12-01"})
    assert parsed == es.ComplianceSummary(None, "2026-12-01", None)


def test_parse_prefers_the_summary_date_over_the_top_level_one() -> None:
    """``compliance.next_due_date`` wins when both are sent."""
    item = {
        "next_date": "2026-01-01",
        "compliance": {"next_due_date": "2026-02-02", "status": "current"},
    }
    assert es.parse_compliance(item).next_date == "2026-02-02"


@pytest.mark.parametrize("status", [None, "", "   ", 7, True, ["overdue"], {"x": 1}])
def test_parse_garbled_status_is_recorded_as_unrecognised(status: object) -> None:
    """A summary whose status is unusable is kept, but never guessed at."""
    parsed = es.parse_compliance({"compliance": {"status": status}})
    assert parsed.status == es.GARBLED_STATUS


@pytest.mark.parametrize("value", ["not a date", "2026-13-45", 20261201, [], {}, ""])
def test_parse_drops_a_garbled_date(value: object) -> None:
    """An unusable date becomes None instead of reaching a page."""
    parsed = es.parse_compliance(
        {"compliance": {"next_due_date": value, "status": "current"}}
    )
    assert parsed.next_date is None
    assert parsed.status == "current"


def test_parse_ignores_extra_fields() -> None:
    """Fields #120 may add later (for example a due kind) do no harm."""
    item = {
        "compliance": {
            "next_due_date": "2027-01-02",
            "status": "overdue",
            "next_due_kind": "annual_report",
            "something_new": {"a": 1},
        },
        "brand_new_top_level": 1,
    }
    parsed = es.parse_compliance(item)
    assert (parsed.status, parsed.next_date) == ("overdue", "2027-01-02")


def test_parse_agent_blank_or_wrong_type_is_none() -> None:
    """A blank or non-text agent name is dropped."""
    for agent in ("  ", 5, None):
        item = {"compliance": {"status": "current", "registered_agent_name": agent}}
        assert es.parse_compliance(item).agent is None


# --------------------------------------------------------------------------- #
# clean_date
# --------------------------------------------------------------------------- #


def test_clean_date_accepts_dates_datetimes_and_timestamps() -> None:
    """Date-like values all come back as ISO date text."""
    assert es.clean_date("2026-12-01") == "2026-12-01"
    assert es.clean_date(" 2026-12-01T10:30:00Z ") == "2026-12-01"
    assert es.clean_date(date(2026, 12, 1)) == "2026-12-01"
    assert es.clean_date(datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)) == (
        "2026-12-01"
    )


@pytest.mark.parametrize("value", [None, "", "x", 5, 1.5, b"2026-12-01"])
def test_clean_date_rejects_everything_else(value: object) -> None:
    """Anything that is not a date reads as no date."""
    assert es.clean_date(value) is None


# --------------------------------------------------------------------------- #
# status_label, the word mapping
# --------------------------------------------------------------------------- #


def test_no_status_means_no_label() -> None:
    """An entity llc-manager reported nothing for shows no label."""
    assert es.status_label(None, None, TODAY) is None
    assert es.status_label(None, _iso(5), TODAY) is None


@pytest.mark.parametrize(
    ("word", "state", "text"),
    [
        ("current", es.State.CURRENT, "Current"),
        ("due_soon", es.State.DUE_SOON, "Due within 60 days"),
        ("overdue", es.State.OVERDUE, "Overdue"),
        ("unknown", es.State.NO_DATE, "No upcoming date"),
    ],
)
def test_known_words_map_to_label_text(word: str, state: es.State, text: str) -> None:
    """Each llc-manager word has one portal state and plain words."""
    label = es.status_label(word, _iso(100) if word == "current" else _iso(10), TODAY)
    assert label is not None
    assert (label.state, label.text) == (state, text)


@pytest.mark.parametrize("word", ["DUE_SOON", " Overdue ", "Current"])
def test_words_are_case_and_padding_insensitive(word: str) -> None:
    """Stored words are matched ignoring case and padding."""
    assert es.status_label(word, _iso(10), TODAY) is not None
    assert es.status_label(word, _iso(10), TODAY).state != es.State.UNAVAILABLE  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "word", ["suspended", "late", "due-soon", "dueSoon", "ok", "0", "green", "None"]
)
def test_unrecognised_words_are_not_available(word: str) -> None:
    """A word outside the vocabulary is never guessed: neutral label."""
    label = es.status_label(word, _iso(10), TODAY)
    assert label == es.StatusLabel(es.State.UNAVAILABLE, "Not available")


def test_garbled_marker_is_not_available() -> None:
    """The marker stored for an unusable status reads as not available."""
    label = es.status_label(es.GARBLED_STATUS, None, TODAY)
    assert label is not None
    assert label.state == es.State.UNAVAILABLE


def test_unknown_is_never_green() -> None:
    """llc-manager's ``unknown`` must not read as current."""
    label = es.status_label("unknown", None, TODAY)
    assert label is not None
    assert label.state not in {es.State.CURRENT, es.State.DUE_SOON}


# --------------------------------------------------------------------------- #
# status_label, date boundaries
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("days", [0, 1, 30, 60])
def test_due_soon_stays_due_soon_from_today_through_sixty_days(days: int) -> None:
    """Today and exactly 60 days ahead are inside the window."""
    label = es.status_label("due_soon", _iso(days), TODAY)
    assert label is not None
    assert label.state == es.State.DUE_SOON


def test_the_portal_does_not_move_dates_across_the_window() -> None:
    """llc-manager owns the 60 day window: a future date is never relabelled."""
    for days in (61, 365):
        label = es.status_label("current", _iso(days), TODAY)
        assert label is not None
        assert label.state == es.State.CURRENT
    # A due_soon far out (a changed window upstream) is shown as reported.
    label = es.status_label("due_soon", _iso(90), TODAY)
    assert label is not None
    assert label.state == es.State.DUE_SOON


def test_a_date_of_today_is_not_overdue() -> None:
    """Due today is not past (llc-manager: due before today is overdue)."""
    for word in ("current", "due_soon"):
        label = es.status_label(word, _iso(0), TODAY)
        assert label is not None
        assert label.state != es.State.OVERDUE


@pytest.mark.parametrize("word", ["current", "due_soon"])
def test_a_cache_that_aged_past_its_date_shows_overdue(word: str) -> None:
    """A date before today turns a cached current or due soon into overdue."""
    label = es.status_label(word, _iso(-1), TODAY)
    assert label == es.StatusLabel(es.State.OVERDUE, "Overdue")


def test_overdue_stays_overdue_for_any_date() -> None:
    """Overdue is never softened, with or without a date."""
    for due in (_iso(-40), _iso(0), _iso(30), None):
        label = es.status_label("overdue", due, TODAY)
        assert label is not None
        assert label.state == es.State.OVERDUE


def test_unusable_date_leaves_the_reported_status_alone() -> None:
    """With no usable date the reported word stands."""
    label = es.status_label("current", "garbage", TODAY)
    assert label is not None
    assert label.state == es.State.CURRENT
    label = es.status_label("due_soon", None, TODAY)
    assert label is not None
    assert label.state == es.State.DUE_SOON


def test_default_today_uses_the_display_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an override, "today" is the display zone's calendar date."""
    monkeypatch.setattr(es, "local_today", lambda: date(2026, 12, 12))
    assert es.status_label("current", "2026-12-11").state == es.State.OVERDUE  # type: ignore[union-attr]
    assert es.status_label("current", "2026-12-12").state == es.State.CURRENT  # type: ignore[union-attr]


def test_local_today_follows_display_timezone(
    monkeypatch: pytest.MonkeyPatch,
    portal_env: dict[str, str],
) -> None:
    """The real helper is the portal's ``local_today`` (DISPLAY_TIMEZONE)."""
    del portal_env
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Pacific/Kiritimati")  # UTC+14
    with freeze_time("2026-12-12 12:00:00"):
        assert es.local_today() == date(2026, 12, 13)
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Pacific/Pago_Pago")  # UTC-11
    with freeze_time("2026-12-12 05:00:00"):
        assert es.local_today() == date(2026, 12, 11)


# --------------------------------------------------------------------------- #
# entity_view
# --------------------------------------------------------------------------- #


def _row(**values: object) -> sqlite3.Row:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    columns = {
        "id": "e1",
        "name": "Example LLC",
        "next_date": None,
        "compliance_status": None,
        **values,
    }
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    conn.execute(f"CREATE TABLE t ({names})")
    conn.execute(f"INSERT INTO t VALUES ({marks})", list(columns.values()))
    return conn.execute("SELECT * FROM t").fetchone()  # type: ignore[no-any-return]


def test_view_adds_a_label_and_keeps_columns() -> None:
    """The view carries every column plus the label."""
    view = es.entity_view(_row(next_date=_iso(5), compliance_status="due_soon"), TODAY)
    assert view["name"] == "Example LLC"
    assert view["status_label"].text == "Due within 60 days"
    assert view["next_date"] == _iso(5)


def test_view_without_a_status_has_no_label() -> None:
    """A row cached before compliance existed has no label."""
    view = es.entity_view(_row(next_date="2026-12-20"), TODAY)
    assert view["status_label"] is None
    assert view["next_date"] == "2026-12-20"


def test_view_cleans_a_garbled_cached_date() -> None:
    """A bad cached date becomes None so the page cannot crash on it."""
    view = es.entity_view(
        _row(next_date="soon-ish", compliance_status="current"), TODAY
    )
    assert view["next_date"] is None
    assert view["status_label"].state == es.State.CURRENT


def test_view_tolerates_a_row_without_the_status_column() -> None:
    """A mapping with no ``compliance_status`` key behaves as unreported."""
    view = es.entity_view({"id": "e1", "name": "X", "next_date": None}, TODAY)
    assert view["status_label"] is None


@pytest.mark.parametrize("word", [None, "unknown", "current", "suspended"])
def test_view_of_a_closed_entity_reads_inactive(word: str | None) -> None:
    """A closed entity never looks live or as if its paperwork is missing."""
    view = es.entity_view(_row(status="Inactive", compliance_status=word), TODAY)
    assert view["status_label"] == es.StatusLabel(es.State.INACTIVE, "Inactive")


@pytest.mark.parametrize(
    ("word", "state"),
    [("overdue", es.State.OVERDUE), ("due_soon", es.State.DUE_SOON)],
)
def test_view_of_a_closed_entity_keeps_a_filing_that_is_due(
    word: str, state: es.State
) -> None:
    """A final filing still owed by a closed entity is never hidden."""
    view = es.entity_view(_row(status="inactive", compliance_status=word), TODAY)
    assert view["status_label"].state == state


@pytest.mark.parametrize("status", [None, "", "active", "current"])
def test_view_of_an_open_entity_keeps_its_label(status: str | None) -> None:
    """Only the word inactive changes the label."""
    view = es.entity_view(_row(status=status, compliance_status="unknown"), TODAY)
    assert view["status_label"].state == es.State.NO_DATE
