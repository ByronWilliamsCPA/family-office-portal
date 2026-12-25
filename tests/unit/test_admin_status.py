# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""``GET /admin/refresh-status``: every service, its state, and the scheduler."""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
from structlog.testing import capture_logs

from app import scheduler

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_NOW = datetime.now(timezone.utc)
_SERVICES = [
    "llc-manager",
    "llc-manager-documents",
    "pp-security-master",
    "xero_crypto",
    "balances",
    "balances-daily",
]


def _ago(**delta: float) -> str:
    return (_NOW - timedelta(**delta)).isoformat()


def _log(db_path: Path, *rows: tuple[str, str, str]) -> None:
    """Add ``(service, status, ran_at)`` rows to the refresh log."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO refresh_log (service, status, message, ran_at) "
            "VALUES (?, ?, CASE ? WHEN 'error' THEN 'ConnectError' END, ?)",
            [(service, status, status, ran_at) for service, status, ran_at in rows],
        )


def _checked(db_path: Path, dataset: str, when: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO dataset_refresh (dataset, refreshed_at) "
            "VALUES (?, ?)",
            (dataset, when),
        )


def _balance(db_path: Path, account_id: str, fetched_at: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO account_balances (account_id, account_name, category, "
            "source, value_cents, as_of, fetched_at) "
            "VALUES (?, 'Example', 'Cash', 'manual_mark', 1, '2026-01-01', ?)",
            (account_id, fetched_at),
        )


async def _status(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/admin/refresh-status")
    assert response.status_code == 200
    return response.json()


def _entries(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["service"]: entry for entry in body["entries"]}


async def test_every_known_service_is_listed_before_anything_runs(
    client: httpx.AsyncClient,
) -> None:
    """A feed that never ran is visible, not missing."""
    async with client:
        body = await _status(client)

    assert [entry["service"] for entry in body["entries"]] == _SERVICES
    states = {name: entry["state"] for name, entry in _entries(body).items()}
    assert states == {
        "llc-manager": "never_run",
        "llc-manager-documents": "never_run",
        "pp-security-master": "never_run",
        "xero_crypto": "never_run",
        "balances": "not_connected",  # no intake key in this environment
        "balances-daily": "never_run",
    }
    for entry in body["entries"]:
        assert entry["last_success_at"] is None
        assert entry["last_duration_ms"] is None
        assert entry["next_run_at"] is None
        assert entry["stale_providers"] == []
    assert body["scheduler_running"] is False


async def test_a_backend_with_no_url_is_not_connected(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_db_path: Path
) -> None:
    """Old log rows do not make a disconnected backend look connected."""
    monkeypatch.delenv("BACKEND_PP_SECURITY_URL")
    _log(tmp_db_path, ("pp-security-master", "success", _ago(days=3)))

    async with client:
        entry = _entries(await _status(client))["pp-security-master"]

    assert entry["state"] == "not_connected"
    assert entry["last_success_at"] == _ago(days=3)


async def test_an_old_success_is_not_forgotten(
    client: httpx.AsyncClient, tmp_db_path: Path
) -> None:
    """Weeks of failures and other services' rows do not push it out of view."""
    _log(tmp_db_path, ("llc-manager-documents", "success", _ago(days=50)))
    _log(tmp_db_path, ("balances", "success", _ago(days=45)))
    _log(tmp_db_path, ("llc-manager-documents", "success", _ago(days=40)))
    _log(
        tmp_db_path,
        *[("llc-manager", "error", _ago(minutes=300 - n)) for n in range(300)],
    )
    _log(tmp_db_path, ("llc-manager-documents", "error", _ago(minutes=1)))

    async with client:
        entries = _entries(await _status(client))

    documents = entries["llc-manager-documents"]
    assert documents["last_success_at"] == _ago(days=40)
    assert documents["last_error_at"] == _ago(minutes=1)
    assert documents["last_error_message"] == "ConnectError"
    assert documents["state"] == "failing"
    assert entries["balances"]["last_success_at"] == _ago(days=45)
    assert entries["llc-manager"]["last_error_at"] == _ago(minutes=1)


async def test_the_newest_run_decides_between_ok_stale_and_failing(
    client: httpx.AsyncClient, tmp_db_path: Path
) -> None:
    """A later success clears a failure; old data is stale even without one."""
    _log(
        tmp_db_path,
        ("llc-manager", "error", _ago(hours=2)),
        ("llc-manager", "success", _ago(hours=1)),
        ("xero_crypto", "success", _ago(hours=30)),
        ("pp-security-master", "success", _ago(hours=1)),
        ("pp-security-master", "error", _ago(minutes=5)),
        ("balances-daily", "success", _ago(hours=72)),
    )
    _checked(tmp_db_path, "entities", _ago(hours=1))
    _checked(tmp_db_path, "positions", _ago(hours=30))
    _checked(tmp_db_path, "holdings", _ago(hours=1))

    async with client:
        entries = _entries(await _status(client))

    assert (entries["llc-manager"]["state"], entries["llc-manager"]["is_stale"]) == (
        "ok",
        False,
    )
    assert (entries["xero_crypto"]["state"], entries["xero_crypto"]["is_stale"]) == (
        "stale",
        True,
    )
    assert entries["pp-security-master"]["state"] == "failing"
    assert entries["pp-security-master"]["is_stale"] is False
    assert entries["balances-daily"]["state"] == "stale"


async def test_the_balance_entry_names_the_silent_provider(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_db_path: Path
) -> None:
    """One provider that stopped is named; the others are not."""
    monkeypatch.setenv("BALANCE_INTAKE_API_KEY", secrets.token_urlsafe(32))
    _balance(tmp_db_path, "pp:a", _ago(hours=1))
    _balance(tmp_db_path, "pp:b", _ago(hours=1))
    _balance(tmp_db_path, "xero:a", _ago(hours=80))
    _log(tmp_db_path, ("balances", "success", _ago(hours=1)))

    async with client:
        entry = _entries(await _status(client))["balances"]

    assert entry["state"] == "stale"
    assert entry["is_stale"] is True
    assert entry["stale_providers"] == ["xero"]


async def test_a_run_records_how_long_it_took(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The duration is logged, stored, and shown for the newest run."""
    ticks = iter([100.0, 102.5, 200.0, 200.004])
    monkeypatch.setattr("app.scheduler._monotonic", lambda: next(ticks, 300.0))
    fake = MagicMock()
    fake.__enter__.return_value = fake
    fake.__exit__.return_value = False
    fake.get.side_effect = [
        httpx.Response(
            200, json=[], request=httpx.Request("GET", "http://backend.test/")
        ),
        httpx.ConnectError("refused"),
    ]

    def run_both() -> None:
        with patch("httpx.Client", return_value=fake):
            scheduler.refresh_entities()
            scheduler.refresh_positions()

    with capture_logs() as logs:
        await asyncio.to_thread(run_both)
    async with client:
        entries = _entries(await _status(client))

    assert entries["llc-manager"]["last_duration_ms"] == 2500
    assert entries["xero_crypto"]["last_duration_ms"] == 4
    ended = {
        e["event"]: e["elapsed_ms"]
        for e in logs
        if e["event"] in {"refresh_succeeded", "refresh_failed"}
    }
    assert ended == {"refresh_succeeded": 2500, "refresh_failed": 4}


async def test_the_running_scheduler_is_reported_with_next_run_times(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app's own scheduler is visible, and so is a pause."""
    monkeypatch.setattr(
        scheduler,
        "JOBS",
        {name: (lambda: None) for name in scheduler.JOBS},
    )
    app = client._transport.app  # noqa: SLF001  # pyright: ignore[reportAttributeAccessIssue]

    async with app.router.lifespan_context(app), client:
        await asyncio.sleep(0.3)
        running = await _status(client)
        app.state.scheduler.pause()
        paused = await _status(client)

    assert running["scheduler_running"] is True
    entries = _entries(running)
    for service in _SERVICES:
        next_run = entries[service]["next_run_at"]
        if service == "balances":  # delivered to the portal, never scheduled
            assert next_run is None
        else:
            assert datetime.fromisoformat(next_run) > datetime.now(timezone.utc)
    assert paused["scheduler_running"] is False
    assert {e["next_run_at"] for e in paused["entries"]} == {None}
