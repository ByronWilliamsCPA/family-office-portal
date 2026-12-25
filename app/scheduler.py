# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""APScheduler jobs and the process-wide SQLite write path.

Each refresh job fetches one dataset with a synchronous ``httpx.Client``,
replaces the cached rows in a single transaction, and records the outcome in
``refresh_log``. On any failure the transaction is not started, so the
previous cached rows stay in place and the section shows stale data rather
than a blank screen (ADR-003).

Account balances are not pulled: the intake route delivers them and calls
``store_balance_delivery`` here, so its write shares ``_WRITE_LOCK`` with the
jobs. ``snapshot_balances_daily`` copies stored balances into the daily
history and calls no backend.

#ASSUME: external resources: backends may be down or return 5xx at any time
(pp-security-master is alpha). #VERIFY: every job catches transport, HTTP,
and payload errors and records ``status='error'`` instead of raising.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

import httpx
import structlog
from apscheduler.events import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
    EVENT_JOB_EXECUTED,
)
from apscheduler.schedulers.background import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
    BackgroundScheduler,
)
from apscheduler.schedulers.base import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
    STATE_RUNNING,
)
from apscheduler.triggers.cron import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
    CronTrigger,
)
from apscheduler.triggers.interval import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
    IntervalTrigger,
)

from app import balances
from app.config import (
    BackendConfigError,
    BackendConnection,
    Settings,
    display_zone,
    load_settings,
)
from app.db import connect_sync
from app.entity_status import clean_date, parse_compliance

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from apscheduler.events import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
        JobExecutionEvent,
    )
    from apscheduler.triggers.base import (  # pyright: ignore[reportMissingTypeStubs]  # APScheduler 3 ships no stubs
        BaseTrigger,
    )

    from app.models import BalanceDelivery

logger = structlog.get_logger(__name__)

_MAX_MESSAGE_LENGTH = 500
_PAGE_SIZE = 100
_MAX_PAGES = 50

# Rate limiting (HTTP 429). llc-manager is expected to allow about 60 requests
# per minute per caller. A limited request waits for the server's ``Retry-After`` (whole
# seconds), never longer than ``RATE_LIMIT_MAX_WAIT_SECONDS``, and a refresh
# makes at most ``RATE_LIMIT_MAX_RETRIES`` retries in total, shared by every
# page it reads, so the longest wait is the product of the two.
# #ASSUME: external resources: a backend that limits callers sends 429, and
# its ``Retry-After`` is either whole seconds or absent; the HTTP-date form
# and any other value get the default wait. The one-minute window means a
# wait of up to 60 seconds is enough for the quota to refill. #VERIFY: check
# ``refresh_log`` and the ``backend_rate_limited`` log events after the first
# real refreshes, and confirm the backend's limit and header with its owner.
# #EDGE: timing: a retry sleeps inside the scheduler thread while holding the
# per-service lock (not the write lock), so a manual trigger for that service
# is skipped as already running until the refresh ends (the route still
# answers 202). The wait is ``threading.Event.wait``: the app lifespan sets
# the shutdown flag before ``scheduler.shutdown(wait=False)``, which ends a
# sleeping retry of a SCHEDULED run at once and fails that refresh without
# writing. A MANUAL trigger is not covered: ``POST /admin/refresh/{service}``
# runs the job as a background task inside the request, and uvicorn waits for
# request tasks before it runs the lifespan shutdown, so the flag is set too
# late. A manual refresh waiting on a rate limit therefore keeps shutdown
# waiting until its wait ends or the container is force-killed, up to about
# 3 minutes plus request time. A request already in flight also runs to its
# own timeout.
# #VERIFY: the longest block is retries times cap (3 x 60 s) plus request
# time, up to 4 requests per refresh at roughly ``BACKEND_TIMEOUT_SECONDS``
# each (httpx applies that timeout per connect, read and write phase, so it is
# a rough figure); confirm the total stays well inside the shortest job
# interval in ``JOB_INTERVAL_HOURS``, that a stop during a scheduled run's
# retry wait ends the process within the stop grace period, and how long a
# stop takes during a manual refresh's retry wait (it is not interrupted).
RATE_LIMIT_MAX_RETRIES = 3
RATE_LIMIT_MAX_WAIT_SECONDS = 60
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 30
_RATE_LIMIT_MIN_WAIT_SECONDS = 1
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERRORS = 500
# Longest digit run that can be at or below the cap; anything longer is
# clamped to the cap without calling ``int``.
_MAX_WAIT_DIGITS = len(str(RATE_LIMIT_MAX_WAIT_SECONDS))

# The HTTP client's timeout applies to each read, so a response sent a byte at
# a time would never time out and would hold its refresh job open. Each body
# must also finish within this many timeouts, and stay under a size that no
# page of rows comes near.
# #ASSUME: external resources: a whole page or summary arrives well within six
# timeouts (60 seconds by default) and is far under 32 MiB.
# #VERIFY: check ``refresh_log`` for ``ReadTimeout`` and "too large" after the
# first real refreshes.
# #EDGE: external resources: the limit starts when the headers have arrived.
# Headers sent a byte at a time are bounded only by the client's header size
# limit, which takes hours to reach.
RESPONSE_DEADLINE_TIMEOUTS = 6
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_monotonic = time.monotonic

# Set by the app lifespan just before the scheduler is shut down, so a
# scheduled run's retry that is sleeping on a 429 ends at once. A manual
# trigger is not interrupted (see the #EDGE note above).
_SHUTDOWN = threading.Event()

# Seconds a job may start late and still run. A busy or briefly paused host
# (a backup, a suspend, a slow start after a reboot) must not cost a whole
# interval, so late runs are kept and merged into one (``coalesce``).
MISFIRE_GRACE_SECONDS = 3600

# Waits before the extra runs a refresh gets when its backend could not answer
# (connection error, timeout or 5xx), for example just after a host restart.
# Counted per job since its last success, so a long outage costs two extra
# calls and then runs on the normal interval. A run that already waited out a
# rate limit gets none, so the two kinds of waiting never stack.
# #ASSUME: timing: both waits end well inside the shortest job interval.
# #VERIFY: tests/unit/test_refresh_retries.py checks this.
EARLY_RETRY_DELAYS_SECONDS: tuple[int, ...] = (300, 900)
# Retry jobs are one-off jobs with their own ids, ``<job>:retry<n>``.
_RETRY_ID_MARK = ":retry"

# Refresh cadences in hours. Each is shorter than the staleness threshold in
# ``app.cache.STALENESS_HOURS`` so one missed run does not mark data stale.
JOB_INTERVAL_HOURS: dict[str, int] = {
    "refresh_entities": 4,
    "refresh_holdings": 2,
    "refresh_positions": 2,
    "refresh_documents": 12,
}

# ``snapshot_balances_daily`` is not a refresh: it copies the balances already
# stored into the durable daily history. It runs once at startup and then
# every day at this local wall-clock time in the display zone. A fixed local
# time, unlike a 24 hour interval, cannot drift across midnight when daylight
# saving time starts or ends, so no local date is skipped. Midday is used
# because no zone changes its clocks then; APScheduler 3 skips the day after
# the spring change for a time just after midnight. A balance delivery also
# snapshots, so a day is covered even when the job is late.
DAILY_SNAPSHOT_TIME: tuple[int, int] = (12, 0)

# The document categories the documents contract allows. A missing or
# unknown category is filed under "Other", never guessed into a specific
# folder, so a will or power of attorney is not filed as an LLC document.
# #ASSUME: data integrity: the document service sends exactly these names,
# with this case. A new or renamed category lands in "Other", and each
# refresh logs ``document_category_unknown`` with a count.
# #VERIFY: after the document service changes its categories, check the
# refresh logs for that event and update this set to match.
DOCUMENT_CATEGORIES: frozenset[str] = frozenset(
    {
        "Estate Planning",
        "LLCs",
        "Trusts",
        "Tax Returns",
        "Insurance",
        "Personal records",
        "Other",
    }
)
_DEFAULT_DOCUMENT_CATEGORY = "Other"

# #CRITICAL: concurrency: APScheduler runs jobs on a thread pool and admins can
# trigger jobs by hand, so writes are serialized through one process-wide lock
# and each service can run only once at a time.
# #VERIFY: tests/unit/test_scheduler.py covers the skip-when-running path.
_WRITE_LOCK = threading.Lock()
_SERVICE_LOCKS: dict[str, threading.Lock] = {}
_SERVICE_LOCKS_GUARD = threading.Lock()


# The cached datasets each refresh service fills.
SERVICE_DATASETS: dict[str, tuple[str, ...]] = {
    "llc-manager": ("entities",),
    "pp-security-master": ("holdings", "performance"),
    "xero_crypto": ("positions",),
    "llc-manager-documents": ("documents",),
}


def _service_lock(service: str) -> threading.Lock:
    with _SERVICE_LOCKS_GUARD:
        return _SERVICE_LOCKS.setdefault(service, threading.Lock())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record(
    service: str,
    status: str,
    *,
    message: str | None = None,
    rows: int | None = None,
    duration_ms: int | None = None,
) -> None:
    """Append one row to ``refresh_log``; never raise.

    Args:
        service (str): Backend service identifier.
        status (str): ``success`` or ``error``.
        message (str | None): Short error description.
        rows (int | None): Rows written on success.
        duration_ms (int | None): How long the run took, when it ran.
    """
    try:
        conn = connect_sync(load_settings().sqlite_path)
        try:
            conn.execute(
                "INSERT INTO refresh_log "
                "(service, status, message, rows, ran_at, duration_ms) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    service,
                    status,
                    (message or "")[:_MAX_MESSAGE_LENGTH] or None,
                    rows,
                    _now(),
                    duration_ms,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        logger.exception("refresh_log_write_failed", service=service)


class RefreshInterruptedError(Exception):
    """A refresh was stopped by app shutdown while it waited on a rate limit."""


class RefreshOutcome(Enum):
    """What one refresh run did, as far as the scheduler needs to know."""

    SUCCEEDED = "succeeded"
    BACKEND_UNAVAILABLE = "backend_unavailable"  # worth an early retry
    NOT_REFRESHED = "not_refreshed"  # skipped, or failed in another way


def _elapsed_ms(started: float) -> int:
    """Return whole milliseconds since a ``_monotonic`` reading."""
    return round((_monotonic() - started) * 1000)


def request_shutdown() -> None:
    """Tell sleeping refresh retries to stop; called before the scheduler stops."""
    _SHUTDOWN.set()


def clear_shutdown() -> None:
    """Clear the shutdown flag; called at app start so a restart waits again."""
    _SHUTDOWN.clear()


def shutdown_requested() -> bool:
    """Report whether a shutdown has been requested.

    Returns:
        bool: True after ``request_shutdown`` and before ``clear_shutdown``.
    """
    return _SHUTDOWN.is_set()


def _sleep(seconds: float) -> None:
    """Wait for a retry, ending early if the app is shutting down.

    Refresh tests replace this; only the tests of this function itself make
    real waits, each under a second.

    Args:
        seconds (float): How long to wait.

    Raises:
        RefreshInterruptedError: If shutdown was requested before or during
            the wait. The refresh then fails and writes nothing.
    """
    if _SHUTDOWN.wait(seconds):
        msg = "Stopped by shutdown while waiting on a rate limit"
        raise RefreshInterruptedError(msg)


def retry_after_seconds(header: str | None) -> float:
    """Turn a ``Retry-After`` header into a bounded wait in seconds.

    Only the whole-seconds form is honored. A missing header, an HTTP-date,
    a negative, fractional or otherwise malformed value gets
    ``RATE_LIMIT_DEFAULT_WAIT_SECONDS``. The result is at least one second
    and at most ``RATE_LIMIT_MAX_WAIT_SECONDS``.

    This parser is deliberately separate from the one in
    ``app/retrieval/embeddings.py``: that one accepts fractional seconds and
    has its own cap and default, while this one takes whole seconds only.

    Args:
        header (str | None): The raw header value, or None when absent.

    Returns:
        float: Seconds to wait before the retry.
    """
    wait = RATE_LIMIT_DEFAULT_WAIT_SECONDS
    if header is not None:
        text = header.strip()
        # ``str.isdigit`` also accepts non-ASCII digits; require ASCII.
        if text.isascii() and text.isdigit():
            digits = text.lstrip("0") or "0"
            # A long run of digits is above the cap; skip ``int`` so a huge
            # value cannot hit Python's integer-string length limit.
            wait = (
                RATE_LIMIT_MAX_WAIT_SECONDS
                if len(digits) > _MAX_WAIT_DIGITS
                else int(digits)
            )
    return float(
        max(_RATE_LIMIT_MIN_WAIT_SECONDS, min(wait, RATE_LIMIT_MAX_WAIT_SECONDS))
    )


class _BoundedBody(httpx.SyncByteStream):
    """A response body that must arrive within a time limit and a size limit.

    Args:
        body (httpx.SyncByteStream): The body as the transport delivers it.
        seconds (float): Time allowed to read all of it.
    """

    def __init__(self, body: httpx.SyncByteStream, seconds: float) -> None:
        self._body = body
        self._deadline = _monotonic() + seconds

    def __iter__(self) -> Iterator[bytes]:
        """Pass the body through until it is late or too large.

        Yields:
            bytes: Each chunk, unchanged.

        Raises:
            httpx.ReadTimeout: If the body is still arriving at the deadline.
            ValueError: If the body grows past ``_MAX_RESPONSE_BYTES``.
        """
        size = 0
        for chunk in self._body:
            if _monotonic() > self._deadline:
                msg = "Response body was not finished in time"
                raise httpx.ReadTimeout(msg)
            size += len(chunk)
            if size > _MAX_RESPONSE_BYTES:
                msg = "Response is too large; refusing it"
                raise ValueError(msg)
            yield chunk

    def close(self) -> None:
        """Close the underlying body."""
        self._body.close()


def _body_limit(seconds: float) -> Callable[[httpx.Response], None]:
    """Build the response hook that limits how long each body may take.

    Args:
        seconds (float): Time allowed for one response body.

    Returns:
        Callable[[httpx.Response], None]: An ``httpx`` response event hook,
        which runs before the body is read.
    """

    def _limit(response: httpx.Response) -> None:
        response.stream = _BoundedBody(
            cast("httpx.SyncByteStream", response.stream), seconds
        )

    return _limit


class _RetryBudget:
    """Retries one refresh may still spend on rate-limited requests.

    Args:
        retries (int): Retries the refresh may spend in total.
    """

    def __init__(self, retries: int = RATE_LIMIT_MAX_RETRIES) -> None:
        self.remaining = retries
        self.waited = False


def _get_json(
    client: httpx.Client,
    url: str,
    params: dict[str, Any] | None = None,
    budget: _RetryBudget | None = None,
) -> Any:  # noqa: ANN401  # JSON payload
    """GET a URL and decode JSON, waiting out HTTP 429 within a bounded budget.

    A 429 response waits ``retry_after_seconds`` and retries while the budget
    has retries left. When it does not, the 429 is raised like any other
    error status, so the refresh fails and keeps its cached rows.

    Args:
        client (httpx.Client): Open client.
        url (str): Endpoint URL.
        params (dict[str, Any] | None): Query parameters.
        budget (_RetryBudget | None): Retries shared with the caller's other
            requests; a fresh budget when omitted.

    Returns:
        Any: The decoded JSON body.
    """
    budget = _RetryBudget() if budget is None else budget
    while True:
        response = client.get(url, params=params)
        if response.status_code != _HTTP_TOO_MANY_REQUESTS or budget.remaining <= 0:
            break
        budget.remaining -= 1
        budget.waited = True
        wait = retry_after_seconds(response.headers.get("Retry-After"))
        logger.warning(
            "backend_rate_limited",
            path=httpx.URL(url).path,
            wait_seconds=wait,
            retries_left=budget.remaining,
        )
        _sleep(wait)
    response.raise_for_status()
    return response.json()


# Errors this module expects from a fetch or a write. Their own text is safe to
# keep; any other error's text may hold anything, so only its class is kept.
_DESCRIBED_ERRORS = (
    RefreshInterruptedError,
    ValueError,
    TypeError,
    KeyError,
    sqlite3.Error,
)


def failure_message(exc: Exception) -> str:
    """Return the text stored for a failed refresh, with no backend address.

    ``httpx`` error text carries the full request URL (an internal host and
    path) and connect errors can carry a host name; admins see this text on
    ``/admin/refresh-status``, so only the error type and an HTTP status are
    kept for those. An encoding error quotes a character of what was being
    sent, which may be the key, and an unforeseen error may quote anything,
    so both are kept as the type alone.

    Args:
        exc (Exception): The error that stopped the refresh.

    Returns:
        str: A short message such as ``HTTPStatusError: HTTP 500``.
    """
    name = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{name}: HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError | UnicodeError):
        return name
    if not isinstance(exc, _DESCRIBED_ERRORS):
        return name
    return f"{name}: {exc}"


def _read_pages(
    client: httpx.Client, url: str, budget: _RetryBudget
) -> tuple[list[dict[str, Any]], int, int]:
    """Read a list endpoint once: a bare list or ``{items, total}`` pages.

    Args:
        client (httpx.Client): Open client.
        url (str): Endpoint URL.
        budget (_RetryBudget): Rate-limit retries for this refresh.

    Returns:
        tuple[list[dict[str, Any]], int, int]: The items, the row count the
        first page announced, and the number of pages read.

    Raises:
        TypeError: If the payload is neither a list nor a paged object.
        ValueError: If the pages stop short of ``total`` or never reach it.
    """
    params: dict[str, Any] = {"page": 1, "size": _PAGE_SIZE}
    payload: object = _get_json(client, url, params, budget)
    if isinstance(payload, list):
        # Each writer decides what to do with an item that is not an object.
        rows = list(cast("list[dict[str, Any]]", payload))
        return rows, len(rows), 1
    if not isinstance(payload, dict) or "items" not in payload:
        msg = "Unexpected payload shape"
        raise TypeError(msg)
    paged = cast("dict[str, Any]", payload)
    items: list[dict[str, Any]] = list(paged["items"])
    total = int(paged.get("total", len(items)))
    page = 1
    while len(items) < total:
        page += 1
        if page > _MAX_PAGES:
            msg = f"More than {_MAX_PAGES} pages; refusing a partial refresh"
            raise ValueError(msg)
        more: dict[str, Any] = dict(
            _get_json(client, url, {"page": page, "size": _PAGE_SIZE}, budget)
        )
        batch: list[dict[str, Any]] = list(more.get("items", []))
        if not batch:
            msg = f"Got {len(items)} of {total} items; refusing a partial refresh"
            raise ValueError(msg)
        items.extend(batch)
    return items, total, page


def _distinct_rows(items: list[Any]) -> int:
    """Count different rows, taking each row without an id as its own.

    Args:
        items (list[Any]): Items as the backend sent them.

    Returns:
        int: Number of distinct ids plus the number of items that have none.
    """
    ids: set[str] = set()
    unnamed = 0
    for item in items:
        row_id = (
            cast("dict[str, Any]", item).get("id") if isinstance(item, dict) else None
        )
        if row_id is None:
            unnamed += 1
        else:
            ids.add(str(row_id))
    return len(ids) + unnamed


def _get_items(
    client: httpx.Client, url: str, budget: _RetryBudget | None = None
) -> list[dict[str, Any]]:
    """Fetch every row of a list endpoint, or raise.

    Pages are cut by offset, so a row edited while they are being read can
    move: one row then arrives twice and another not at all, while the count
    still adds up. When several pages hold fewer different rows than the
    total, the whole list is read once more.

    A rate-limited page is retried (see ``_get_json``) with one retry budget
    for the whole fetch. If a later page stays limited, the error is raised
    and the pages already read are discarded with it: a partial set is never
    returned, so the caller keeps the previous cached rows.

    Args:
        client (httpx.Client): Open client.
        url (str): Endpoint URL.
        budget (_RetryBudget | None): Rate-limit retries for this refresh; a
            fresh budget when omitted.

    Returns:
        list[dict[str, Any]]: All items across pages.

    Raises:
        TypeError: If the payload is neither a list nor a paged object.
        ValueError: If the pages do not add up to ``total`` distinct rows. The
            refresh then fails and the previous cached rows are kept, rather
            than replacing them with a partial set.
    """
    budget = _RetryBudget() if budget is None else budget
    for _attempt in range(2):
        items, total, pages = _read_pages(client, url, budget)
        if pages == 1 or _distinct_rows(items) >= total:
            return items
        logger.warning("refresh_rows_moved", path=httpx.URL(url).path)
    msg = "Rows moved between pages twice; refusing a partial refresh"
    raise ValueError(msg)


def _run_refresh(
    service: str,
    *,
    backend: str,
    fetch: Callable[[httpx.Client, str, _RetryBudget], Any],
    write: Callable[[sqlite3.Connection, Any, str], int],
) -> RefreshOutcome:
    """Fetch, replace cached rows, and log the outcome for one dataset.

    A backend whose URL is unset is not connected: the job logs one line and
    makes no outbound call. A URL with a blank key is refused the same way
    and recorded as an error, so a request never goes out without its key.

    Args:
        service (str): Service identifier recorded in ``refresh_log``.
        backend (str): Backend settings key, for example ``llc_manager``.
        fetch (Callable[[httpx.Client, str, _RetryBudget], Any]): Pulls the
            payload, spending the given rate-limit retries.
        write (Callable[[sqlite3.Connection, Any, str], int]): Writes rows
            inside an open transaction and returns the row count.

    Returns:
        RefreshOutcome: Whether rows were stored and, if not, whether an early
        retry is worthwhile.
    """
    try:
        connection = load_settings().backend_connection(backend)
    except BackendConfigError as exc:
        logger.warning(
            "refresh_skipped_backend_misconfigured", service=service, detail=str(exc)
        )
        _record(service, "error", message=str(exc))
        return RefreshOutcome.NOT_REFRESHED
    if connection is None:
        logger.info("refresh_skipped_not_connected", service=service, backend=backend)
        return RefreshOutcome.NOT_REFRESHED
    lock = _service_lock(service)
    if not lock.acquire(blocking=False):
        logger.info("refresh_skipped_already_running", service=service)
        return RefreshOutcome.NOT_REFRESHED
    try:
        return _refresh_once(service, connection=connection, fetch=fetch, write=write)
    finally:
        lock.release()


def _backend_unavailable(exc: Exception) -> bool:
    """Report whether a failure is one that may clear within minutes.

    Args:
        exc (Exception): The error that stopped the fetch.

    Returns:
        bool: True for a transport error (including a timeout) or a 5xx answer.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= _HTTP_SERVER_ERRORS
    return isinstance(exc, httpx.TransportError)


def _refresh_once(
    service: str,
    *,
    connection: BackendConnection,
    fetch: Callable[[httpx.Client, str, _RetryBudget], Any],
    write: Callable[[sqlite3.Connection, Any, str], int],
) -> RefreshOutcome:
    settings = load_settings()
    budget = _RetryBudget()
    started = _monotonic()
    headers = {"Accept": "application/json", "X-API-Key": connection.api_key}
    try:
        limit = settings.backend_timeout_seconds * RESPONSE_DEADLINE_TIMEOUTS
        with httpx.Client(
            timeout=settings.backend_timeout_seconds,
            headers=headers,
            event_hooks={"response": [_body_limit(limit)]},
        ) as client:
            payload = fetch(client, connection.url.rstrip("/"), budget)
    except Exception as exc:  # noqa: BLE001  # every run must leave a record
        elapsed = _elapsed_ms(started)
        logger.warning(
            "refresh_failed",
            service=service,
            error=type(exc).__name__,
            elapsed_ms=elapsed,
        )
        _record(service, "error", message=failure_message(exc), duration_ms=elapsed)
        if _backend_unavailable(exc) and not budget.waited:
            return RefreshOutcome.BACKEND_UNAVAILABLE
        return RefreshOutcome.NOT_REFRESHED
    fetched_at = _now()
    try:
        with _WRITE_LOCK:
            conn = connect_sync(settings.sqlite_path)
            try:
                with conn:
                    count = write(conn, payload, fetched_at)
                    # A refresh may rightly store no rows, so the rows cannot
                    # say when the dataset was last checked.
                    conn.executemany(
                        "INSERT INTO dataset_refresh (dataset, refreshed_at) "
                        "VALUES (?, ?) ON CONFLICT (dataset) DO UPDATE SET "
                        "refreshed_at = excluded.refreshed_at",
                        [(name, fetched_at) for name in SERVICE_DATASETS[service]],
                    )
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001  # every run must leave a record
        elapsed = _elapsed_ms(started)
        logger.warning(
            "refresh_write_failed",
            service=service,
            error=type(exc).__name__,
            elapsed_ms=elapsed,
        )
        _record(service, "error", message=failure_message(exc), duration_ms=elapsed)
        return RefreshOutcome.NOT_REFRESHED
    elapsed = _elapsed_ms(started)
    logger.info("refresh_succeeded", service=service, rows=count, elapsed_ms=elapsed)
    _record(service, "success", rows=count, duration_ms=elapsed)
    return RefreshOutcome.SUCCEEDED


# --------------------------------------------------------------------------- #
# Entities from llc-manager
# --------------------------------------------------------------------------- #


def _entity_identity(item: object) -> tuple[str, str] | None:
    """Return an entity's ID and name, or None when it cannot be listed.

    Args:
        item (object): One element of the entities answer.

    Returns:
        tuple[str, str] | None: ID as text and display name, or None when the
        item is not an object or either is missing or blank.
    """
    if not isinstance(item, dict):
        return None
    record = cast("dict[str, Any]", item)
    raw = record.get("id")
    name = record.get("name") or record.get("legal_name")
    if isinstance(raw, bool) or not isinstance(raw, str | int):
        return None
    if not str(raw).strip() or not isinstance(name, str) or not name.strip():
        return None
    return str(raw), name


def _write_entities(
    conn: sqlite3.Connection, items: list[dict[str, Any]], fetched_at: str
) -> int:
    """Replace the cached entities, skipping any item that cannot be listed.

    One incomplete record upstream must not freeze every entity at its old
    values. An answer with no usable item at all is a changed contract, not an
    empty estate, so it fails and keeps the cache.

    Args:
        conn (sqlite3.Connection): Open connection inside a transaction.
        items (list[dict[str, Any]]): Items from the entities endpoint.
        fetched_at (str): ISO 8601 refresh time.

    Returns:
        int: Number of entities written.

    Raises:
        ValueError: If there are items and none is usable.
    """
    usable = [
        (identity, item)
        for item in items
        if (identity := _entity_identity(item)) is not None
    ]
    if len(usable) < len(items):
        logger.warning("entities_skipped", count=len(items) - len(usable))
        if not usable:
            msg = "No usable entity in the answer"
            raise ValueError(msg)
    conn.execute("DELETE FROM entities")
    for (entity_id, name), item in usable:
        compliance = parse_compliance(item)
        active = item.get("is_active")
        status = item.get("status") or (
            None if active is None else ("active" if active else "inactive")
        )
        conn.execute(
            "INSERT INTO entities (id, name, type, state, agent, status, next_date, "
            "compliance_status, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entity_id,
                name,
                item.get("type") or item.get("entity_type"),
                item.get("state") or item.get("formation_state"),
                item.get("agent") or compliance.agent,
                status,
                compliance.next_date,
                compliance.status,
                fetched_at,
            ),
        )
    return len(usable)


def refresh_entities() -> RefreshOutcome:
    """Refresh the entities cache from llc-manager.

    Returns:
        RefreshOutcome: What the run did.
    """
    return _run_refresh(
        "llc-manager",
        backend="llc_manager",
        fetch=lambda client, base, budget: _get_items(
            client, f"{base}/api/v1/entities", budget
        ),
        write=_write_entities,
    )


# --------------------------------------------------------------------------- #
# Holdings and performance from pp-security-master
# --------------------------------------------------------------------------- #


def _amount(row: dict[str, Any], key: str) -> float | str | None:
    """Return a backend number that SQLite can store as a number, or None.

    #EDGE: external resource: a backend may send ``"N/A"``, an object or a
    non-finite number where a number belongs. One such value is stored as
    missing ("Not available" on the page) instead of failing the refresh or
    the page. #VERIFY: tests/integration/test_bad_backend_values.py.

    Args:
        row (dict[str, Any]): One item from the backend.
        key (str): Field name.

    Returns:
        float | str | None: The value unchanged when it is a finite number or
        text holding one, otherwise None (logged by field name only).
    """
    value = row.get(key)
    if value is None:
        return None
    if isinstance(value, int | float | str) and not isinstance(value, bool):
        try:
            if Decimal(str(value)).is_finite():
                return value
        except InvalidOperation:
            pass
    logger.warning("refresh_value_unreadable", field=key)
    return None


def _write_holdings(
    conn: sqlite3.Connection, payload: dict[str, Any], fetched_at: str
) -> int:
    holdings: list[dict[str, Any]] = list(payload["holdings"])
    performance: list[dict[str, Any]] = list(payload.get("performance", []))
    conn.execute("DELETE FROM holdings")
    conn.execute("DELETE FROM performance")
    for row in holdings:
        conn.execute(
            "INSERT INTO holdings (id, security_name, sector, current_value, "
            "allocation_pct, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(row["id"]),
                row["security_name"],
                row.get("sector"),
                _amount(row, "current_value"),
                _amount(row, "allocation_pct"),
                fetched_at,
            ),
        )
    for row in performance:
        conn.execute(
            "INSERT INTO performance (date, total_value, benchmark, fetched_at) "
            "VALUES (?, ?, ?, ?)",
            (
                row["date"],
                _amount(row, "total_value"),
                _amount(row, "benchmark"),
                fetched_at,
            ),
        )
    return len(holdings)


def refresh_holdings() -> RefreshOutcome:
    """Refresh holdings and performance from pp-security-master.

    Returns:
        RefreshOutcome: What the run did.
    """
    return _run_refresh(
        "pp-security-master",
        backend="pp_security",
        fetch=lambda client, base, budget: _get_json(
            client, f"{base}/api/v1/portfolio/summary", budget=budget
        ),
        write=_write_holdings,
    )


# --------------------------------------------------------------------------- #
# Crypto positions from xero-crypto
# --------------------------------------------------------------------------- #


def _write_positions(
    conn: sqlite3.Connection, items: list[dict[str, Any]], fetched_at: str
) -> int:
    conn.execute("DELETE FROM positions")
    for row in items:
        conn.execute(
            "INSERT INTO positions (id, asset, quantity, usd_value, fetched_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(row["id"]),
                row["asset"],
                _amount(row, "quantity"),
                _amount(row, "usd_value"),
                fetched_at,
            ),
        )
    return len(items)


def refresh_positions() -> RefreshOutcome:
    """Refresh crypto positions from xero-crypto.

    Returns:
        RefreshOutcome: What the run did.
    """
    return _run_refresh(
        "xero_crypto",
        backend="xero_crypto",
        fetch=lambda client, base, budget: _get_items(
            client, f"{base}/api/v1/positions", budget
        ),
        write=_write_positions,
    )


# --------------------------------------------------------------------------- #
# Documents from llc-manager
# --------------------------------------------------------------------------- #


def _document_category(item: dict[str, Any]) -> str:
    """Return the item's category when allowed, otherwise "Other".

    Args:
        item (dict[str, Any]): One document from the contract endpoint.

    Returns:
        str: One of ``DOCUMENT_CATEGORIES``.
    """
    category = item.get("category")
    if isinstance(category, str) and category in DOCUMENT_CATEGORIES:
        return category
    return _DEFAULT_DOCUMENT_CATEGORY


def _is_unknown_category(item: dict[str, Any]) -> bool:
    """Report whether the item names a category the portal does not know.

    Args:
        item (dict[str, Any]): One document from the contract endpoint.

    Returns:
        bool: True when a category is present but not allowed.
    """
    category = item.get("category")
    if category is None:
        return False
    return not (isinstance(category, str) and category in DOCUMENT_CATEGORIES)


def _document_id(item: dict[str, Any]) -> str | None:
    """Return a usable document ID, or None.

    An ID must be text or a whole number, and must form one URL path
    segment: not blank, not ``.`` or ``..``, and without ``/``.

    Args:
        item (dict[str, Any]): One document from the contract endpoint.

    Returns:
        str | None: The ID as text, or None when it is missing or unusable.
    """
    raw = item.get("id")
    if isinstance(raw, bool) or not isinstance(raw, str | int):
        return None
    doc_id = str(raw).strip()
    if not doc_id or doc_id in {".", ".."} or "/" in doc_id:
        return None
    return doc_id


def _document_title(item: dict[str, Any]) -> str | None:
    """Return the trimmed title, or None when it is missing or blank.

    Args:
        item (dict[str, Any]): One document from the contract endpoint.

    Returns:
        str | None: The title, or None when it is not usable text.
    """
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    return title.strip()


def _optional_text(item: dict[str, Any], key: str) -> str | None:
    """Return a scalar field as text, or None for a missing or odd value.

    Args:
        item (dict[str, Any]): One document from the contract endpoint.
        key (str): Field name.

    Returns:
        str | None: Text for a string or number; None for anything else,
        including null, true or false, lists and objects.
    """
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    return str(value)


def _document_row(item: object, fetched_at: str) -> tuple[tuple[Any, ...], bool] | None:
    """Turn one contract document into a cache row, or None to skip it.

    Args:
        item (object): One element of the contract endpoint's ``items``.
        fetched_at (str): ISO 8601 refresh time.

    Returns:
        tuple[tuple[Any, ...], bool] | None: Column values for
        ``documents`` and whether the item named an unknown category, or
        None when the item has no usable ID or title.
    """
    if not isinstance(item, dict):
        logger.warning("document_skipped", reason="not_an_object")
        return None
    record = cast("dict[str, Any]", item)
    doc_id = _document_id(record)
    if doc_id is None:
        logger.warning("document_skipped", reason="no_usable_id")
        return None
    title = _document_title(record)
    if title is None:
        # The ID is logged, never the title, which may be personal.
        logger.warning("document_skipped", reason="no_usable_title", id=doc_id)
        return None
    row = (
        doc_id,
        title,
        _document_category(record),
        _optional_text(record, "entity_id"),
        _optional_text(record, "document_type"),
        clean_date(record.get("document_date")),
        0 if record.get("is_confidential") is False else 1,
        _optional_text(record, "created_at"),
        _optional_text(record, "updated_at"),
        f"/documents/{doc_id}/preview",
        fetched_at,
    )
    return row, _is_unknown_category(record)


def _write_documents(
    conn: sqlite3.Connection, items: list[Any], fetched_at: str
) -> int:
    """Replace cached document metadata with the documents-contract fields.

    #CRITICAL: security: ``is_confidential`` fails closed. Only a JSON
    ``false`` makes a document visible to Viewers; a missing, null or
    non-boolean flag hides it. #VERIFY: tests/unit/test_scheduler.py covers
    each case.

    A malformed item (no usable ID or title, or a repeated ID) is skipped
    and logged by ID rather than failing the whole refresh. Skipping fails
    closed: the item is not shown, and the rest of the cache, including any
    change to ``is_confidential``, still updates.

    Args:
        conn (sqlite3.Connection): Open connection inside a transaction.
        items (list[Any]): Documents from the contract endpoint.
        fetched_at (str): ISO 8601 refresh time.

    Returns:
        int: Number of documents written.
    """
    conn.execute("DELETE FROM documents")
    seen: set[str] = set()
    unknown_categories = 0
    for item in items:
        parsed = _document_row(item, fetched_at)
        if parsed is None:
            continue
        row, unknown_category = parsed
        doc_id = str(row[0])
        if doc_id in seen:
            logger.warning("document_skipped", reason="duplicate_id", id=doc_id)
            continue
        seen.add(doc_id)
        unknown_categories += unknown_category
        conn.execute(
            "INSERT INTO documents (id, name, category, entity_id, document_type, "
            "document_date, is_confidential, added_at, modified_at, proxy_url, "
            "fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    if unknown_categories:
        logger.warning("document_category_unknown", count=unknown_categories)
    return len(seen)


def refresh_documents() -> RefreshOutcome:
    """Refresh document metadata from llc-manager.

    Returns:
        RefreshOutcome: What the run did.
    """
    return _run_refresh(
        "llc-manager-documents",
        backend="llc_manager",
        fetch=lambda client, base, budget: _get_items(
            client, f"{base}/api/v1/documents", budget
        ),
        write=_write_documents,
    )


# --------------------------------------------------------------------------- #
# Account balances: intake writes and the daily history snapshot
# --------------------------------------------------------------------------- #

_BALANCES_SERVICE = "balances"
_BALANCES_DAILY_SERVICE = "balances-daily"


def store_balance_delivery(delivery: BalanceDelivery) -> list[str]:
    """Store a validated balance delivery and today's snapshot in one transaction.

    This is the only writer the intake route calls. It runs under the same
    process-wide write lock as the scheduler jobs and is blocking, so the
    route runs it in a worker thread. On any database error the transaction
    is rolled back (the previous rows and history stay), the failure is
    recorded in ``refresh_log`` by error class only, and the error is raised.

    #CRITICAL: concurrency: the intake writes while scheduled jobs may also be
    writing. #VERIFY: the write holds ``_WRITE_LOCK``
    (``tests/unit/test_balance_jobs.py``) and the app runs one worker.

    Args:
        delivery (BalanceDelivery): Rows already checked by the intake model.

    Returns:
        list[str]: Providers whose rows were replaced.

    Raises:
        sqlite3.Error: If the database write fails; nothing was changed.
    """
    settings = load_settings()
    fetched_at = _now()
    today = balances.local_today().isoformat()
    try:
        with _WRITE_LOCK:
            conn = connect_sync(settings.sqlite_path)
            try:
                with conn:
                    count = balances.replace_balances(conn, delivery.items, fetched_at)
                    balances.drop_unreported_from_day(conn, today, delivery.providers())
                    balances.snapshot_daily(conn, today)
            finally:
                conn.close()
    except sqlite3.Error as exc:
        logger.warning("balance_delivery_failed", error=type(exc).__name__)
        _record(_BALANCES_SERVICE, "error", message=type(exc).__name__)
        raise
    providers = delivery.providers()
    logger.info("balance_delivery_stored", rows=count, providers=providers)
    _record(_BALANCES_SERVICE, "success", rows=count)
    return providers


def snapshot_balances_daily() -> None:
    """Copy today's stored balances into the durable daily history.

    Runs once at startup and then daily at ``DAILY_SNAPSHOT_TIME`` local. A
    database error is recorded in ``refresh_log`` (error class only) and not
    raised, so the next run tries again; any other error is left to the
    scheduler, which logs it. A run is skipped when the previous one is still
    going.
    """
    lock = _service_lock(_BALANCES_DAILY_SERVICE)
    if not lock.acquire(blocking=False):
        logger.info("refresh_skipped_already_running", service=_BALANCES_DAILY_SERVICE)
        return
    try:
        started = _monotonic()
        today = balances.local_today().isoformat()
        try:
            with _WRITE_LOCK:
                conn = connect_sync(load_settings().sqlite_path)
                try:
                    with conn:
                        count = balances.snapshot_daily(conn, today)
                finally:
                    conn.close()
        except sqlite3.Error as exc:
            logger.warning(
                "balance_snapshot_failed",
                service=_BALANCES_DAILY_SERVICE,
                error=type(exc).__name__,
            )
            _record(
                _BALANCES_DAILY_SERVICE,
                "error",
                message=type(exc).__name__,
                duration_ms=_elapsed_ms(started),
            )
            return
        elapsed = _elapsed_ms(started)
        logger.info("balance_snapshot_written", rows=count, elapsed_ms=elapsed)
        _record(_BALANCES_DAILY_SERVICE, "success", rows=count, duration_ms=elapsed)
    finally:
        lock.release()


# Scheduled jobs. Every job except ``snapshot_balances_daily`` runs on the
# interval in ``JOB_INTERVAL_HOURS``; each job also runs once at startup.
# Account balances arrive through the intake endpoint instead of a pull.
# #ASSUME: external resources: pp-security-master is alpha, so its contract
# (``/api/v1/portfolio/summary``) can change and its 500 responses are
# expected. A failed refresh keeps the last cached rows and the page shows
# them as out of date.
# #VERIFY: check ``refresh_log`` and the Portfolio page after the first real
# delivery from pp-security-master and xero_crypto.
# #EDGE: timing: a connected backend is called at every startup (the job runs
# once on start), so a restart loop makes repeated calls to the backend.
# #VERIFY: confirm the backends tolerate one call per restart.
JOBS: dict[str, Callable[[], object]] = {
    "refresh_entities": refresh_entities,
    "refresh_holdings": refresh_holdings,
    "refresh_positions": refresh_positions,
    "refresh_documents": refresh_documents,
    "snapshot_balances_daily": snapshot_balances_daily,
}

# Admin trigger names (``POST /admin/refresh/{service}``) mapped to jobs.
TRIGGERS: dict[str, Callable[[], object]] = {
    "entities": refresh_entities,
    "holdings": refresh_holdings,
    "positions": refresh_positions,
    "documents": refresh_documents,
}


def _trigger(name: str, zone: tzinfo) -> BaseTrigger:
    """Build the trigger for one job.

    Args:
        name (str): Job name from ``JOBS``.
        zone (tzinfo): Display zone for the daily snapshot's local time.

    Returns:
        BaseTrigger: A daily trigger at ``DAILY_SNAPSHOT_TIME`` in ``zone`` for
        the snapshot job, otherwise an interval trigger from
        ``JOB_INTERVAL_HOURS``.
    """
    if name == "snapshot_balances_daily":
        hour, minute = DAILY_SNAPSHOT_TIME
        return CronTrigger(hour=hour, minute=minute, timezone=zone)
    return IntervalTrigger(hours=JOB_INTERVAL_HOURS[name], timezone=timezone.utc)


def _early_retry_listener(
    scheduler: BackgroundScheduler,
) -> Callable[[JobExecutionEvent], None]:
    """Build the listener that brings a job forward after an unavailable backend.

    A one-off job is added rather than moving the interval job's next run: the
    scheduler advances that time after handing the job to a worker, so a very
    fast failure could have its change overwritten.

    Args:
        scheduler (BackgroundScheduler): Scheduler the retries are added to.

    Returns:
        Callable[[JobExecutionEvent], None]: Listener for finished jobs.
    """
    used: dict[str, int] = {}

    def _after_run(event: JobExecutionEvent) -> None:
        name = str(cast("object", event.job_id)).partition(_RETRY_ID_MARK)[0]
        result = cast("object", event.retval)  # pyright: ignore[reportUnknownMemberType]
        if result is RefreshOutcome.SUCCEEDED:
            used.pop(name, None)
            return
        if result is not RefreshOutcome.BACKEND_UNAVAILABLE:
            return
        attempt = used.get(name, 0)
        if shutdown_requested() or attempt >= len(EARLY_RETRY_DELAYS_SECONDS):
            return
        job = cast("Any", scheduler.get_job(name))  # pyright: ignore[reportUnknownMemberType]
        if job is None:
            return
        used[name] = attempt + 1
        delay = EARLY_RETRY_DELAYS_SECONDS[attempt]
        scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
            job.func,
            "date",
            run_date=datetime.now(timezone.utc) + timedelta(seconds=delay),
            id=f"{name}{_RETRY_ID_MARK}{attempt + 1}",
            replace_existing=True,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
        )
        logger.info(
            "refresh_retry_scheduled",
            job=name,
            attempt=attempt + 1,
            delay_seconds=delay,
        )

    return _after_run


def scheduler_is_running(scheduler: BackgroundScheduler) -> bool:
    """Say whether a scheduler is started and not paused.

    Args:
        scheduler (BackgroundScheduler): The app's scheduler.

    Returns:
        bool: True only while it is handing out jobs.
    """
    return scheduler.state == STATE_RUNNING  # pyright: ignore[reportUnknownMemberType]


def next_run_times(scheduler: BackgroundScheduler) -> dict[str, datetime]:
    """Return when each job runs next, counting its pending early retries.

    Args:
        scheduler (BackgroundScheduler): A running scheduler.

    Returns:
        dict[str, datetime]: Job name from ``JOBS`` to its earliest next run.
    """
    times: dict[str, datetime] = {}
    for job in cast("list[Any]", scheduler.get_jobs()):  # pyright: ignore[reportUnknownMemberType]
        name = str(job.id).partition(_RETRY_ID_MARK)[0]
        upcoming: datetime | None = job.next_run_time
        if upcoming is not None and (name not in times or upcoming < times[name]):
            times[name] = upcoming
    return times


def build_scheduler(settings: Settings | None = None) -> BackgroundScheduler:
    """Create a scheduler with every job, each run once at startup.

    Args:
        settings (Settings | None): Settings that name the display zone used
            for the daily snapshot's local time. When omitted, the snapshot
            runs at that time in UTC.

    Returns:
        BackgroundScheduler: Configured, not yet started.
    """
    zone: tzinfo = display_zone(settings) if settings is not None else timezone.utc
    scheduler = BackgroundScheduler(timezone="UTC")
    start = datetime.now(timezone.utc)
    for name, job in JOBS.items():
        scheduler.add_job(  # pyright: ignore[reportUnknownMemberType]
            job,
            _trigger(name, zone),
            id=name,
            next_run_time=start,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
        )
    scheduler.add_listener(  # pyright: ignore[reportUnknownMemberType]
        _early_retry_listener(scheduler), EVENT_JOB_EXECUTED
    )
    return scheduler
