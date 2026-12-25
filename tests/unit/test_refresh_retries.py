# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Late starts and early retries of the scheduled refresh jobs.

A refresh that cannot reach its backend gets a small number of early retries
before the job returns to its normal interval. A run that starts late (a busy
or paused host) still runs. The scheduler tests use a real scheduler with fake
jobs and delays of a fraction of a second.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app import scheduler

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from apscheduler.schedulers.background import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
        BackgroundScheduler,
    )

_REQUEST = httpx.Request("GET", "http://llc-manager.test/api/v1/documents")


def _wait_for(condition: Callable[[], bool], seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting for the scheduler"
        time.sleep(0.01)


@pytest.fixture
def running(portal_env: dict[str, str]) -> Iterator[list[BackgroundScheduler]]:
    """Collect schedulers a test starts, and stop them afterwards."""
    del portal_env
    started: list[BackgroundScheduler] = []
    yield started
    for sched in started:
        sched.shutdown(wait=True)


def _start_with(
    monkeypatch: pytest.MonkeyPatch,
    running: list[BackgroundScheduler],
    job: Callable[[], Any],
) -> BackgroundScheduler:
    """Start a scheduler whose only job is ``job``, with very short retries."""
    monkeypatch.setattr(scheduler, "JOBS", {"refresh_documents": job})
    monkeypatch.setattr(scheduler, "EARLY_RETRY_DELAYS_SECONDS", (0.05, 0.05))
    sched = scheduler.build_scheduler()
    running.append(sched)
    sched.start()  # pyright: ignore[reportUnknownMemberType]
    return sched


def _next_run_in(sched: BackgroundScheduler) -> timedelta:
    job = sched.get_job("refresh_documents")
    return job.next_run_time - datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Late starts
# --------------------------------------------------------------------------- #


def test_every_job_tolerates_a_start_up_to_an_hour_late() -> None:
    """A late run is run, not dropped, and late runs are merged into one."""
    jobs = scheduler.build_scheduler().get_jobs()

    assert {job.misfire_grace_time for job in jobs} == {3600}
    assert all(job.coalesce for job in jobs)


def test_a_late_scheduler_start_still_runs_the_start_up_jobs(
    monkeypatch: pytest.MonkeyPatch, running: list[BackgroundScheduler]
) -> None:
    """Over a second between building and starting loses no startup refresh."""
    ran: set[str] = set()
    names = [name for name in scheduler.JOBS if name.startswith("refresh_")]
    monkeypatch.setattr(
        scheduler,
        "JOBS",
        {name: (lambda name=name: ran.add(name)) for name in names},
    )
    sched = scheduler.build_scheduler()
    running.append(sched)
    time.sleep(1.2)

    sched.start()  # pyright: ignore[reportUnknownMemberType]

    _wait_for(lambda: ran == set(names))


# --------------------------------------------------------------------------- #
# Early retries
# --------------------------------------------------------------------------- #


def test_an_unreachable_backend_is_retried_twice_and_then_left(
    monkeypatch: pytest.MonkeyPatch, running: list[BackgroundScheduler]
) -> None:
    """The first run plus two early retries, then the normal interval."""
    runs: list[int] = []

    def job() -> object:
        runs.append(1)
        return scheduler.RefreshOutcome.BACKEND_UNAVAILABLE

    sched = _start_with(monkeypatch, running, job)

    _wait_for(lambda: len(runs) == 3)
    time.sleep(0.3)
    assert len(runs) == 3
    assert _next_run_in(sched) > timedelta(hours=11)


def test_a_success_allows_early_retries_again(
    monkeypatch: pytest.MonkeyPatch, running: list[BackgroundScheduler]
) -> None:
    """The retries are counted from the last success, not for ever."""
    outcomes = iter(
        [
            scheduler.RefreshOutcome.BACKEND_UNAVAILABLE,
            scheduler.RefreshOutcome.BACKEND_UNAVAILABLE,
            scheduler.RefreshOutcome.SUCCEEDED,
        ]
    )
    runs: list[int] = []

    def job() -> object:
        runs.append(1)
        return next(outcomes, scheduler.RefreshOutcome.BACKEND_UNAVAILABLE)

    sched = _start_with(monkeypatch, running, job)
    _wait_for(lambda: len(runs) == 3)
    time.sleep(0.2)
    assert len(runs) == 3

    # The next scheduled run fails again.
    sched.modify_job("refresh_documents", next_run_time=datetime.now(timezone.utc))

    _wait_for(lambda: len(runs) == 6)


@pytest.mark.parametrize("outcome", ["NOT_REFRESHED", "SUCCEEDED", None])
def test_other_outcomes_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    running: list[BackgroundScheduler],
    outcome: str | None,
) -> None:
    """A skipped, rejected or successful run waits for its interval."""
    runs: list[int] = []

    def job() -> object:
        runs.append(1)
        return None if outcome is None else scheduler.RefreshOutcome[outcome]

    sched = _start_with(monkeypatch, running, job)

    _wait_for(lambda: len(runs) == 1)
    time.sleep(0.3)
    assert len(runs) == 1
    assert [job.id for job in sched.get_jobs()] == ["refresh_documents"]


def test_no_retry_is_scheduled_during_shutdown(
    monkeypatch: pytest.MonkeyPatch, running: list[BackgroundScheduler]
) -> None:
    """A run that fails while the app is stopping adds nothing to do."""
    runs: list[int] = []

    def job() -> object:
        runs.append(1)
        scheduler.request_shutdown()
        return scheduler.RefreshOutcome.BACKEND_UNAVAILABLE

    sched = _start_with(monkeypatch, running, job)

    _wait_for(lambda: len(runs) == 1)
    time.sleep(0.3)
    assert len(runs) == 1
    assert [job.id for job in sched.get_jobs()] == ["refresh_documents"]


def test_the_retry_delays_are_few_and_inside_the_shortest_interval() -> None:
    """Retries end well before the next normal run of any job."""
    delays = scheduler.EARLY_RETRY_DELAYS_SECONDS
    assert 1 <= len(delays) <= 3
    assert sum(delays) < min(scheduler.JOB_INTERVAL_HOURS.values()) * 3600


# --------------------------------------------------------------------------- #
# What a refresh reports about its own failure
# --------------------------------------------------------------------------- #


def _client(*answers: httpx.Response | Exception) -> MagicMock:
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.get.side_effect = list(answers)
    return client


def _response(status: int, payload: Any = None) -> httpx.Response:  # noqa: ANN401
    return httpx.Response(status, json=payload, request=_REQUEST)


def _refresh(*answers: httpx.Response | Exception) -> object:
    with (
        patch("httpx.Client", return_value=_client(*answers)),
        patch("app.scheduler._sleep"),
    ):
        return scheduler.refresh_documents()


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        _response(500),
        _response(503),
    ],
    ids=["connect", "timeout", "500", "503"],
)
def test_a_backend_that_cannot_answer_is_worth_a_retry(
    portal_env: dict[str, str], failure: httpx.Response | Exception
) -> None:
    """Connection errors, timeouts and 5xx answers may soon clear."""
    del portal_env
    assert _refresh(failure) is scheduler.RefreshOutcome.BACKEND_UNAVAILABLE


@pytest.mark.parametrize(
    "answers",
    [
        (_response(401),),
        (_response(404),),
        (_response(200, "not a list"),),
        (_response(429), _response(429), _response(429), _response(429)),
        # A retry after a rate-limit wait would stack on top of that wait.
        (_response(429), _response(503)),
    ],
    ids=["401", "404", "bad payload", "still limited", "limited then 503"],
)
def test_other_failures_are_not_retried_early(
    portal_env: dict[str, str], answers: tuple[httpx.Response, ...]
) -> None:
    """A rejected request will be rejected again; a limited one already waited."""
    del portal_env
    assert _refresh(*answers) is scheduler.RefreshOutcome.NOT_REFRESHED


def test_a_successful_refresh_reports_success(portal_env: dict[str, str]) -> None:
    """A stored set of rows ends the retries."""
    del portal_env
    assert _refresh(_response(200, [])) is scheduler.RefreshOutcome.SUCCEEDED


def test_a_write_failure_is_not_retried_early(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """Only the backend being unavailable brings the job forward."""
    del portal_env
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        conn.execute("DROP TABLE documents")

    assert _refresh(_response(200, [])) is scheduler.RefreshOutcome.NOT_REFRESHED
