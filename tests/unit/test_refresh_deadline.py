# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""A response that arrives very slowly, or never ends, cannot hold a refresh.

The HTTP client's timeout applies to each read, so a body sent one byte at a
time would otherwise keep a job running for as long as the backend liked.
"""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import httpx
import pytest

from app import scheduler

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class _Clock:
    """A monotonic clock the fake backend moves forward."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Replace the scheduler's clock."""
    fake = _Clock()
    monkeypatch.setattr("app.scheduler._monotonic", fake)
    return fake


def _seed_position(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO positions (id, asset, fetched_at) "
            "VALUES ('old', 'COIN', '2026-01-01T00:00:00+00:00')"
        )


def _state(db_path: Path) -> tuple[list[str], list[tuple[str, str | None]]]:
    with closing(sqlite3.connect(db_path)) as conn:
        ids = [row[0] for row in conn.execute("SELECT id FROM positions")]
        log = conn.execute("SELECT status, message FROM refresh_log").fetchall()
    return ids, log


def _refresh_from(body: Iterator[bytes]) -> object:
    """Run a refresh through a real client whose backend streams ``body``."""
    real_client = httpx.Client
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=body))

    def client(**kwargs: Any) -> httpx.Client:  # noqa: ANN401
        return real_client(transport=transport, **kwargs)

    with patch("httpx.Client", side_effect=client):
        return scheduler.refresh_positions()


def test_a_body_still_arriving_after_the_deadline_is_abandoned(
    portal_env: dict[str, str], tmp_db_path: Path, clock: _Clock
) -> None:
    """Six timeouts is the limit for one response; the old rows stay."""
    del portal_env
    _seed_position(tmp_db_path)
    sent: list[int] = []

    def trickle() -> Iterator[bytes]:
        for number in range(1000):
            clock.now += 9.0
            sent.append(number)
            yield b" "

    outcome = _refresh_from(trickle())

    assert outcome is scheduler.RefreshOutcome.BACKEND_UNAVAILABLE
    assert _state(tmp_db_path) == (["old"], [("error", "ReadTimeout")])
    # The default timeout is 10 seconds, so the seventh chunk is past 60.
    assert len(sent) == 7


def test_a_slow_body_inside_the_deadline_is_kept(
    portal_env: dict[str, str], tmp_db_path: Path, clock: _Clock
) -> None:
    """A slow but finishing answer is not cut off."""
    del portal_env

    def slow() -> Iterator[bytes]:
        for part in (b"[", b'{"id": "p1", "asset": "COIN"}', b"]"):
            clock.now += 19.0
            yield part

    assert _refresh_from(slow()) is scheduler.RefreshOutcome.SUCCEEDED
    assert _state(tmp_db_path) == (["p1"], [("success", None)])


def test_an_oversized_body_is_abandoned(
    portal_env: dict[str, str], tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endless fast body is stopped before it fills memory."""
    del portal_env
    _seed_position(tmp_db_path)
    monkeypatch.setattr("app.scheduler._MAX_RESPONSE_BYTES", 1000)

    def endless() -> Iterator[bytes]:
        while True:
            yield b" " * 400

    assert _refresh_from(endless()) is scheduler.RefreshOutcome.NOT_REFRESHED
    ids, ((status, message),) = _state(tmp_db_path)
    assert (ids, status) == (["old"], "error")
    assert "too large" in (message or "")


def test_a_backend_is_asked_not_to_compress(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """The size limit counts bytes received, which compression would shrink."""
    del portal_env, tmp_db_path
    asked: list[str | None] = []
    real_client = httpx.Client

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers.get("Accept-Encoding"))
        return httpx.Response(200, json=[])

    def client(**kwargs: Any) -> httpx.Client:  # noqa: ANN401
        return real_client(transport=httpx.MockTransport(answer), **kwargs)

    with patch("httpx.Client", side_effect=client):
        scheduler.refresh_positions()

    assert asked == ["identity"]


def test_a_trickling_server_cannot_hold_the_job(
    portal_env: dict[str, str], tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a real socket, every read is quick but the answer never completes."""
    del portal_env
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
            try:
                # Five seconds of single bytes, then give up.
                for _ in range(100):
                    connection.sendall(b" ")
                    time.sleep(0.05)
            except OSError:
                pass

    server = threading.Thread(target=serve, daemon=True)
    server.start()
    monkeypatch.setenv(
        "BACKEND_XERO_CRYPTO_URL", f"http://127.0.0.1:{listener.getsockname()[1]}"
    )
    monkeypatch.setenv("BACKEND_TIMEOUT_SECONDS", "0.2")
    started = time.monotonic()

    with closing(listener):
        outcome = scheduler.refresh_positions()
        elapsed = time.monotonic() - started
        server.join(timeout=10)

    assert outcome is scheduler.RefreshOutcome.BACKEND_UNAVAILABLE
    assert _state(tmp_db_path)[1] == [("error", "ReadTimeout")]
    assert elapsed < 4
