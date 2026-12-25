# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Admin routes (refresh status and manual triggers). Admin role only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from fastapi.responses import HTMLResponse
from starlette.responses import (
    Response,  # noqa: TC002  # FastAPI reads return annotations at runtime
)

from app import cache
from app.config import Settings, load_settings
from app.models import (
    RefreshLogEntry,
    RefreshStatusResponse,
    RefreshTriggerRequest,
    RefreshTriggerResponse,
    ServiceState,
)
from app.origin import refuse_cross_origin
from app.scheduler import TRIGGERS, next_run_times, scheduler_is_running
from app.templating import render

if TYPE_CHECKING:
    import aiosqlite

router = APIRouter(prefix="/admin", tags=["admin"])


@dataclass(frozen=True)
class _Service:
    """One thing that writes to the refresh log.

    Attributes:
        name (str): Its name in ``refresh_log``.
        job (str | None): Scheduled job that runs it, if any.
        backend (str | None): Backend settings key it needs, if any.
        dataset (str | None): Cached dataset whose age judges it, if any.
    """

    name: str
    job: str | None = None
    backend: str | None = None
    dataset: str | None = None


# Every known service, in the order listed. Balances are delivered to the
# portal rather than fetched, and the daily snapshot fills no dataset.
_SERVICES: tuple[_Service, ...] = (
    _Service("llc-manager", "refresh_entities", "llc_manager", "entities"),
    _Service("llc-manager-documents", "refresh_documents", "llc_manager", "documents"),
    _Service("pp-security-master", "refresh_holdings", "pp_security", "holdings"),
    _Service("xero_crypto", "refresh_positions", "xero_crypto", "positions"),
    _Service("balances", dataset="balances"),
    _Service("balances-daily", "snapshot_balances_daily"),
)
# The snapshot runs once a day, so one missed day is allowed before it counts
# as stale.
_SNAPSHOT_STALE_HOURS = 48


def _is_connected(service: _Service, settings: Settings) -> bool:
    if service.backend is not None:
        return settings.is_connected(service.backend)
    if service.name == "balances":
        return settings.balance_intake_enabled()
    return True


async def _entry(
    service: _Service, runs: list[aiosqlite.Row], settings: Settings
) -> RefreshLogEntry:
    """Summarize one service from its newest success and error rows.

    Args:
        service (_Service): The service.
        runs (list[aiosqlite.Row]): Its newest success and newest error.
        settings (Settings): Current settings, to tell whether it is connected.

    Returns:
        RefreshLogEntry: The summary, without its next run time.
    """
    success = next((r for r in runs if r["status"] == "success"), None)
    error = next((r for r in runs if r["status"] == "error"), None)
    newest = max(runs, key=lambda r: int(r["id"]), default=None)
    if service.dataset is not None:
        stale = await cache.is_stale(
            service.dataset, cache.STALENESS_HOURS[service.dataset]
        )
    else:
        stale = cache.is_older_than(
            cache.parse_timestamp_or_none(success["ran_at"]) if success else None,
            _SNAPSHOT_STALE_HOURS,
        )
    providers: list[str] = []
    if service.name == "balances":
        times = await cache.get_balance_provider_times()
        providers = [
            provider
            for provider, delivered in times.items()
            if cache.is_older_than(delivered, cache.STALENESS_HOURS["balances"])
        ]
    state: ServiceState
    if not _is_connected(service, settings):
        state = "not_connected"
    elif newest is None:
        state = "never_run"
    elif newest["status"] == "error":
        state = "failing"
    else:
        state = "stale" if stale else "ok"
    return RefreshLogEntry(
        service=service.name,
        last_success_at=str(success["ran_at"]) if success else None,
        last_error_at=str(error["ran_at"]) if error else None,
        last_error_message=error["message"] if error else None,
        is_stale=stale,
        state=state,
        last_duration_ms=newest["duration_ms"] if newest else None,
        stale_providers=providers,
    )


@router.get(
    "/refresh-status",
    summary="Per-service refresh log",
    status_code=status.HTTP_200_OK,
)
async def refresh_status(request: Request) -> RefreshStatusResponse:
    """Return the state, last success and last failure of every service.

    Authentication: Admin only (ADR-005).

    Args:
        request (Request): Current request.

    Returns:
        RefreshStatusResponse: One entry per known service, and whether the
        scheduler is running.
    """
    settings = load_settings()
    runs: dict[str, list[aiosqlite.Row]] = {}
    for row in await cache.get_refresh_log():
        runs.setdefault(str(row["service"]), []).append(row)
    # Absent when the scheduler is switched off.
    scheduler = getattr(request.app.state, "scheduler", None)
    running = scheduler is not None and scheduler_is_running(scheduler)
    upcoming = next_run_times(scheduler) if scheduler is not None and running else {}
    entries: list[RefreshLogEntry] = []
    for service in _SERVICES:
        entry = await _entry(service, runs.get(service.name, []), settings)
        next_run = upcoming.get(service.job) if service.job else None
        entry.next_run_at = next_run.isoformat() if next_run else None
        entries.append(entry)
    return RefreshStatusResponse(entries=entries, scheduler_running=running)


@router.post(
    "/refresh/{service}",
    dependencies=[Depends(refuse_cross_origin)],
    summary="Trigger a manual refresh",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        403: {"description": "Cross-site post"},
        422: {"description": "Validation error"},
    },
)
async def trigger_refresh(
    service: Literal["entities", "holdings", "positions", "documents"],
    body: RefreshTriggerRequest,
    background: BackgroundTasks,
) -> RefreshTriggerResponse:
    """Run the named refresh job after the response is sent.

    Authentication: Admin only (ADR-005).

    Args:
        service (Literal["entities", "holdings", "positions", "documents"]):
            Dataset to refresh.
        body (RefreshTriggerRequest): Trigger options. Refreshes always run
            now; ``force`` is echoed for compatibility.
        background (BackgroundTasks): FastAPI background task queue.

    Returns:
        RefreshTriggerResponse: Confirmation that the job was queued.
    """
    background.add_task(TRIGGERS[service])
    return RefreshTriggerResponse(service=service, scheduled=True, forced=body.force)


@router.get(
    "/manual-marks",
    summary="Accounts valued by hand",
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
)
async def manual_marks(request: Request) -> Response:
    """List accounts whose value is entered by hand, oldest first.

    Authentication: Admin only; the middleware refuses a Viewer with the
    standard access-denied answer before this runs.

    Args:
        request (Request): Current request.

    Returns:
        Response: Rendered page with each account and the age of its value.
    """
    return render(
        request,
        "pages/manual_marks.html",
        section="admin",
        marks=await cache.get_manual_marks(),
    )
