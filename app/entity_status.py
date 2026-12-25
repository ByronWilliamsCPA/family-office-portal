# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Entity compliance status: llc-manager's vocabulary mapped to portal labels.

This is the one place that knows llc-manager's names. llc-manager PR #120 adds
a ``compliance`` object to every entity response::

    "compliance": {
        "next_due_date": "2026-04-01" | null,
        "status": "current" | "due_soon" | "overdue" | "unknown",
        "registered_agent_name": "..." | null
    }

If a name or a status word changes, edit the constants below and nothing else.
Everything here is optional: an llc-manager without ``compliance`` yields no
label and no date, and the pages render as they did before.

#ASSUME: external resources: llc-manager #120 ships the shape above, with
``current`` / ``due_soon`` / ``overdue`` / ``unknown`` and a 60 day window.
#VERIFY: re-read llc-manager ``schemas/compliance.py`` and
``services/compliance.py`` before this is relied on; the tests in
``tests/unit/test_entity_status.py`` pin the vocabulary used here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, cast

from app.config import local_today

# --- llc-manager field names (the only place they appear) ------------------
COMPLIANCE_KEY = "compliance"
NEXT_DATE_KEY = "next_due_date"
STATUS_KEY = "status"
AGENT_KEY = "registered_agent_name"

# Words llc-manager uses for the three states the portal shows.
VOCABULARY_CURRENT = "current"
VOCABULARY_DUE_SOON = "due_soon"
VOCABULARY_OVERDUE = "overdue"
# llc-manager says this when nothing is outstanding to judge.
VOCABULARY_UNKNOWN = "unknown"

# The portal's own word for a closed entity, stored in ``entities.status``.
ENTITY_STATUS_INACTIVE = "inactive"

# Stored when ``compliance`` is present but its status is missing or unusable.
GARBLED_STATUS = "unrecognised"

# llc-manager's "due soon" window (its DUE_SOON_DAYS), used only in label text.
DUE_SOON_DAYS = 60


class State(str, Enum):  # noqa: UP042  # StrEnum needs Python 3.11; the minimum is 3.10
    """The states a status label can be in; templates choose colours by these."""

    CURRENT = "current"
    DUE_SOON = "due_soon"
    OVERDUE = "overdue"
    NO_DATE = "no_date"
    INACTIVE = "inactive"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class StatusLabel:
    """Plain-English status shown beside an entity.

    Attributes:
        state (State): Drives the colour in the template.
        text (str): The words people read; colour is never the only signal.
    """

    state: State
    text: str


_LABELS: dict[State, StatusLabel] = {
    State.CURRENT: StatusLabel(State.CURRENT, "Current"),
    State.DUE_SOON: StatusLabel(State.DUE_SOON, f"Due within {DUE_SOON_DAYS} days"),
    State.OVERDUE: StatusLabel(State.OVERDUE, "Overdue"),
    # llc-manager's "unknown" also covers an entity with everything already
    # filed, so the words must not suggest a record is missing.
    State.NO_DATE: StatusLabel(State.NO_DATE, "No upcoming date"),
    State.INACTIVE: StatusLabel(State.INACTIVE, "Inactive"),
    State.UNAVAILABLE: StatusLabel(State.UNAVAILABLE, "Not available"),
}

# llc-manager status word -> portal state. A word not listed here is never
# guessed at: it becomes "Not available".
_STATE_BY_WORD: dict[str, State] = {
    VOCABULARY_CURRENT: State.CURRENT,
    VOCABULARY_DUE_SOON: State.DUE_SOON,
    VOCABULARY_OVERDUE: State.OVERDUE,
    VOCABULARY_UNKNOWN: State.NO_DATE,
}


@dataclass(frozen=True)
class ComplianceSummary:
    """Compliance fields read from one llc-manager entity item.

    Attributes:
        status (str | None): Lower-case status word as reported, ``None`` when
            llc-manager sent no compliance summary at all.
        next_date (str | None): ISO date text, ``None`` when absent or invalid.
        agent (str | None): Registered agent display name, if any.
    """

    status: str | None
    next_date: str | None
    agent: str | None


def clean_date(value: object) -> str | None:
    """Return ``value`` as an ISO date string, or None when it is not a date.

    Args:
        value (object): Candidate date from the backend or the cache.

    Returns:
        str | None: ``YYYY-MM-DD`` text, or None for anything else.
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError:
        return None


def _clean_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def parse_compliance(item: dict[str, Any]) -> ComplianceSummary:
    """Read the optional compliance fields from one llc-manager entity item.

    Never raises: a missing, null or malformed summary gives ``status=None``
    (no label), and a malformed date or name is dropped. A top-level
    ``next_date`` is still honoured when there is no compliance date.

    Args:
        item (dict[str, Any]): One entity from ``GET /api/v1/entities``.

    Returns:
        ComplianceSummary: Fields ready to store.
    """
    block: object = item.get(COMPLIANCE_KEY)
    legacy_date = clean_date(item.get("next_date"))
    if not isinstance(block, dict):
        return ComplianceSummary(status=None, next_date=legacy_date, agent=None)
    fields = cast("dict[str, object]", block)
    raw = fields.get(STATUS_KEY)
    word = raw.strip().lower() if isinstance(raw, str) and raw.strip() else None
    return ComplianceSummary(
        status=word or GARBLED_STATUS,
        next_date=clean_date(fields.get(NEXT_DATE_KEY)) or legacy_date,
        agent=_clean_text(fields.get(AGENT_KEY)),
    )


def status_label(
    status: str | None, next_date: str | None, today: date | None = None
) -> StatusLabel | None:
    """Map a stored status word to the label to show.

    Rules:

    * No stored status: no label (llc-manager sent no summary).
    * A word outside llc-manager's vocabulary: "Not available".
    * ``unknown``: neutral "No upcoming date".
    * A cached ``current`` or ``due_soon`` whose date is now strictly before
      today (in ``DISPLAY_TIMEZONE``) shows as overdue, because the cache has
      aged past the date. Dates in the future are never changed: llc-manager
      owns the 60 day window.

    Args:
        status (str | None): Stored status word.
        next_date (str | None): Stored ISO date.
        today (date | None): Override for tests; defaults to local today.

    Returns:
        StatusLabel | None: The label, or None when nothing was reported.
    """
    if status is None:
        return None
    state = _STATE_BY_WORD.get(str(status).strip().lower(), State.UNAVAILABLE)
    if state in {State.CURRENT, State.DUE_SOON}:
        due = clean_date(next_date)
        if due is not None and date.fromisoformat(due) < (today or local_today()):
            state = State.OVERDUE
    return _LABELS[state]


def is_closed(row: Any) -> bool:  # noqa: ANN401  # sqlite3.Row or mapping
    """Return True when the cached entity row says the entity is closed.

    Args:
        row (Any): Entity row or view with a ``status`` column.

    Returns:
        bool: True only for the word ``inactive``.
    """
    return str(row["status"] or "").strip().lower() == ENTITY_STATUS_INACTIVE


def entity_view(row: Any, today: date | None = None) -> dict[str, Any]:  # noqa: ANN401
    """Turn a cached entity row into a template-ready mapping.

    ``next_date`` is cleaned (an unusable cached date becomes None) and
    ``status_label`` is added. A closed entity reads "Inactive" unless a
    filing is overdue or due soon. Tolerates a row with no
    ``compliance_status``.

    Args:
        row (Any): ``aiosqlite.Row`` or mapping of the entities table.
        today (date | None): Override for tests.

    Returns:
        dict[str, Any]: The row's columns plus ``status_label``.
    """
    view = {key: row[key] for key in row.keys()}  # noqa: SIM118  # sqlite3.Row has no __iter__ of keys
    view["next_date"] = clean_date(view.get("next_date"))
    label = status_label(view.get("compliance_status"), view["next_date"], today)
    # A final filing a closed entity still owes keeps its own label.
    owed = label is not None and label.state in {State.OVERDUE, State.DUE_SOON}
    if "status" in view and is_closed(view) and not owed:
        label = _LABELS[State.INACTIVE]
    view["status_label"] = label
    return view
