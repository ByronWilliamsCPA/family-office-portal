# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The stale-data warning someone who can fix it sees, and log pruning.

One WARNING per out-of-date dataset or balance provider, at most once a day,
naming it and its age and nothing else.
"""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import pytest
from freezegun import freeze_time
from structlog.testing import capture_logs

from app import scheduler

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _environment(portal_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    del portal_env
    monkeypatch.setenv("BALANCE_INTAKE_API_KEY", secrets.token_urlsafe(32))


def _sql(db_path: Path, query: str, *values: object) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        return conn.execute(query, values).fetchall()


def _checked(db_path: Path, dataset: str, age: timedelta) -> None:
    _sql(
        db_path,
        "INSERT OR REPLACE INTO dataset_refresh VALUES (?, ?)",
        dataset,
        (_NOW - age).isoformat(),
    )


def _all_fresh(db_path: Path) -> None:
    for dataset in ("entities", "documents", "holdings", "positions"):
        _checked(db_path, dataset, timedelta(hours=1))
    _balance(db_path, "pp:a", timedelta(hours=1))


def _balance(db_path: Path, account_id: str, age: timedelta) -> None:
    _sql(
        db_path,
        "INSERT OR REPLACE INTO account_balances (account_id, account_name, "
        "category, source, value_cents, as_of, fetched_at) "
        "VALUES (?, 'Secret Account Name', 'Cash', 'manual_mark', 98765432, "
        "'2026-01-01', ?)",
        account_id,
        (_NOW - age).isoformat(),
    )


def _check(at: datetime = _NOW) -> list[dict[str, Any]]:
    """Run the check at a given time and return its stale-data events."""
    with freeze_time(at), capture_logs() as logs:
        scheduler.check_stale_data()
    return [entry for entry in logs if entry["event"] == "data_stale"]


def _named(events: list[dict[str, Any]]) -> set[tuple[str, str | None, int | None]]:
    return {(e["dataset"], e.get("provider"), e["age_hours"]) for e in events}


def test_each_stale_dataset_and_provider_is_warned_about(tmp_db_path: Path) -> None:
    """Names and ages only, at WARNING level."""
    _all_fresh(tmp_db_path)
    _checked(tmp_db_path, "documents", timedelta(hours=30))
    _checked(tmp_db_path, "positions", timedelta(hours=5))
    _balance(tmp_db_path, "xero:a", timedelta(hours=50))
    _balance(tmp_db_path, "xero:b", timedelta(hours=50))

    events = _check()

    assert _named(events) == {
        ("documents", None, 30),
        ("positions", None, 5),
        ("balances", "xero", 50),
    }
    assert {e["log_level"] for e in events} == {"warning"}
    allowed = {"event", "log_level", "dataset", "provider", "age_hours"}
    assert all(set(e) <= allowed for e in events)
    assert "Secret" not in str(events)
    assert "987654" not in str(events)


def test_fresh_data_is_not_warned_about(tmp_db_path: Path) -> None:
    """Nothing to say when everything is current."""
    _all_fresh(tmp_db_path)

    assert _check() == []


def test_a_dataset_never_filled_has_no_age(tmp_db_path: Path) -> None:
    """A connected feed that never worked is stale too."""
    del tmp_db_path

    assert _named(_check()) == {
        ("entities", None, None),
        ("documents", None, None),
        ("holdings", None, None),
        ("positions", None, None),
        ("balances", None, None),
    }


def test_unconnected_feeds_are_not_warned_about(
    tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backend with no URL, or balances with no key, is not a failure."""
    del tmp_db_path
    for name in (
        "BACKEND_LLC_MANAGER_URL",
        "BACKEND_PP_SECURITY_URL",
        "BALANCE_INTAKE_API_KEY",
    ):
        monkeypatch.delenv(name)

    assert _named(_check()) == {("positions", None, None)}


def test_a_warning_is_repeated_daily_not_on_every_check(tmp_db_path: Path) -> None:
    """The record is in the database, so a restart does not repeat it."""
    _all_fresh(tmp_db_path)
    _checked(tmp_db_path, "documents", timedelta(hours=30))

    def documents(hours: int) -> list[int]:
        at = _NOW + timedelta(hours=hours)
        return [e["age_hours"] for e in _check(at) if e["dataset"] == "documents"]

    assert documents(0) == [30]
    assert documents(1) == []
    assert documents(23) == []
    assert documents(25) == [55]
    assert _sql(
        tmp_db_path, "SELECT COUNT(*) FROM stale_warnings WHERE subject = 'documents'"
    ) == [(1,)]


def test_a_clock_set_back_does_not_silence_warnings(tmp_db_path: Path) -> None:
    """A record dated in the future is ignored."""
    _all_fresh(tmp_db_path)
    _checked(tmp_db_path, "documents", timedelta(hours=30))
    assert len(_check(_NOW + timedelta(days=30))) > 0

    assert [e["dataset"] for e in _check()] == ["documents"]


def test_a_database_that_cannot_be_written_still_warns(tmp_db_path: Path) -> None:
    """A full disk may be why the data is stale."""
    _all_fresh(tmp_db_path)
    _checked(tmp_db_path, "documents", timedelta(hours=30))
    _sql(tmp_db_path, "DROP TABLE stale_warnings")

    assert [e["dataset"] for e in _check()] == ["documents"]


def test_the_check_runs_hourly_after_start_up_has_had_time_to_refresh() -> None:
    """It must not report data that the start-up refresh is about to replace."""
    jobs = {job.id: job for job in scheduler.build_scheduler().get_jobs()}
    job = jobs["check_stale_data"]

    assert job.trigger.interval == timedelta(hours=1)
    delay = job.next_run_time - datetime.now(timezone.utc)
    assert timedelta(minutes=9) < delay <= timedelta(minutes=10)


# --------------------------------------------------------------------------- #
# Refresh log pruning
# --------------------------------------------------------------------------- #


def test_old_log_rows_are_pruned_but_the_newest_of_each_kind_stays(
    tmp_db_path: Path,
) -> None:
    """The daily job trims the log without forgetting any service."""
    now = datetime.now(timezone.utc)

    def add(service: str, status: str, days: int) -> None:
        _sql(
            tmp_db_path,
            "INSERT INTO refresh_log (service, status, message, ran_at) "
            "VALUES (?, ?, ?, ?)",
            service,
            status,
            f"{service} {status} {days}",
            (now - timedelta(days=days)).isoformat(),
        )

    add("llc-manager", "success", 400)
    add("llc-manager", "success", 300)  # newest success, however old
    add("llc-manager", "error", 250)
    add("llc-manager", "error", 200)  # newest error
    add("xero_crypto", "success", 181)
    add("xero_crypto", "success", 179)  # inside the keep window
    add("xero_crypto", "success", 1)

    scheduler.snapshot_balances_daily()

    kept = {
        row[0]
        for row in _sql(
            tmp_db_path,
            "SELECT message FROM refresh_log WHERE service != 'balances-daily'",
        )
    }
    assert kept == {
        "llc-manager success 300",
        "llc-manager error 200",
        "xero_crypto success 179",
        "xero_crypto success 1",
    }
