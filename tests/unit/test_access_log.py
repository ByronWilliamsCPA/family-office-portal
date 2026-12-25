# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The server's request log never holds what a person searched for."""

from __future__ import annotations

import asyncio
import importlib
import logging
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import uvicorn
from uvicorn.logging import AccessFormatter

from app.access_log import DropQueryString, install_access_log_filter

if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send

SEARCH_TEXT = "example%20private%20words"  # made up
UVICORN_FORMAT = '%s - "%s %s HTTP/%s" %d'


def _record(message: Any, args: Any) -> logging.LogRecord:  # noqa: ANN401
    """Build a log record the way a logger would, then filter it.

    Args:
        message (Any): Message or format string.
        args (Any): Arguments to the message.

    Returns:
        logging.LogRecord: The record after filtering.
    """
    record = logging.LogRecord("uvicorn.access", 20, "x.py", 1, message, args, None)
    assert DropQueryString().filter(record) is True
    return record


def test_the_request_line_keeps_its_path_and_loses_the_query() -> None:
    """uvicorn's own formatter still works on the shortened record."""
    path = f"/documents/search?q={SEARCH_TEXT}&view=entity"
    record = _record(UVICORN_FORMAT, ("10.0.0.1:5000", "GET", path, "1.1", 200))
    assert record.getMessage() == '10.0.0.1:5000 - "GET /documents/search HTTP/1.1" 200'
    line = AccessFormatter("%(request_line)s %(status_code)s", use_colors=False).format(
        record
    )
    assert line == "GET /documents/search HTTP/1.1 200 OK"


@pytest.mark.parametrize(
    ("message", "args", "expected"),
    [
        (f'"GET /a?q={SEARCH_TEXT} HTTP/1.1" 200', None, '"GET /a HTTP/1.1" 200'),
        (f'"GET /a?q={SEARCH_TEXT} HTTP/1.1" 200', (), '"GET /a HTTP/1.1" 200'),
        ('"%s" %d', (f"GET /a?q={SEARCH_TEXT} HTTP/1.1", 200), '"GET /a HTTP/1.1" 200'),
        ("%(m)s %(p)s", ({"m": "GET", "p": f"/a?q={SEARCH_TEXT}"},), "GET /a"),
        (
            UVICORN_FORMAT + " %s",
            ("c", "GET", f"/a?q={SEARCH_TEXT}", "2", 200, 0.1),
            'c - "GET /a HTTP/2" 200 0.1',
        ),
        ("no request here", None, "no request here"),
        (
            UVICORN_FORMAT,
            (None, "GET", "/a", "1.1", 200),
            'None - "GET /a HTTP/1.1" 200',
        ),
    ],
)
def test_other_record_shapes_are_cleaned_and_still_format(
    message: str,
    args: Any,  # noqa: ANN401
    expected: str,
) -> None:
    """A different layout loses the query too, and never raises."""
    assert _record(message, args).getMessage() == expected


@pytest.mark.parametrize("message", [None, 7, {"path": "/a"}])
def test_a_message_that_is_not_text_is_left_alone(message: object) -> None:
    """Logging allows any object as the message."""
    assert _record(message, None).msg == message


def test_the_filter_is_added_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starting the app twice in one process does not stack filters."""
    for name in ("uvicorn.access", "uvicorn.error"):
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    install_access_log_filter()
    install_access_log_filter()
    for name in ("uvicorn.access", "uvicorn.error"):
        assert len(logging.getLogger(name).filters) == 1


async def _hello(scope: Scope, receive: Receive, send: Send) -> None:
    """Answer every request with an empty 200.

    Args:
        scope (Scope): ASGI connection scope.
        receive (Receive): ASGI receive channel.
        send (Send): ASGI send channel.
    """
    del receive
    if scope["type"] == "http":
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


@pytest.mark.usefixtures("portal_env")
@pytest.mark.parametrize("protocol", ["h11", "httptools"])
async def test_a_real_server_does_not_log_the_query(
    capfd: pytest.CaptureFixture[str],
    protocol: Any,  # noqa: ANN401
) -> None:
    """The installed uvicorn, with its default logging, prints only the path.

    This also fails if a uvicorn upgrade moves the query somewhere the filter
    does not look.
    """
    importlib.import_module("app.main")
    config = uvicorn.Config(
        _hello, host="127.0.0.1", port=0, http=protocol, lifespan="off"
    )
    # The order the real process uses: uvicorn sets logging up, then the app
    # module is imported and adds the filter.
    install_access_log_filter()
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(trust_env=False) as ac:
            response = await ac.get(
                f"http://127.0.0.1:{port}/documents/search?q={SEARCH_TEXT}"
            )
        assert response.status_code == 200
    finally:
        server.should_exit = True
        await task
    captured = capfd.readouterr()
    printed = captured.out + captured.err
    assert "GET /documents/search HTTP/1.1" in printed
    assert SEARCH_TEXT not in printed


@pytest.mark.usefixtures("portal_env")
def test_starting_the_app_installs_the_filter() -> None:
    """The production entry point is what adds it."""
    # A fresh interpreter: in this one an earlier test has installed it already,
    # so importing the app here would prove nothing.
    code = (
        "import logging, app.main\n"
        "print([type(f).__name__ for f in logging.getLogger('uvicorn.access').filters])"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[2],
        timeout=60,
    )
    assert DropQueryString.__name__ in done.stdout
