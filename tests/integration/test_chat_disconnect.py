# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Leaving the page while a question runs, driven over raw ASGI.

The tests call the application directly so that they decide when the browser
goes away. Leaving must stop the work and give back both the person's one
question slot and the model slot, at whatever point it happens, and leave no
task behind. Every value is made up.
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import anyio.to_thread
import httpx
import pytest
from structlog.testing import capture_logs

from app.chat.client import CHAT_GATE, CHAT_SLOTS, ChatClient
from app.chat.limits import MSG_BUSY, ChatLimiter
from app.routes import chat as chat_route
from tests.unit.chat_fakes import (
    FakeSearcher,
    chat_answer,
    connect_search,
    doc_result,
    random_key,
    write_instructions,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from app.chat.settings import ChatConnection
    from app.retrieval.search import SearchRequest, SearchResponse

QUESTION = "What does the operating agreement say about distributions?"
ANSWER = "Distributions are quarterly."


@pytest.fixture(autouse=True)
def limiter(monkeypatch: pytest.MonkeyPatch) -> ChatLimiter:
    """Give every test a fresh limiter.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        ChatLimiter: The limiter the route uses in this test.
    """
    fresh = ChatLimiter()
    monkeypatch.setattr(chat_route, "LIMITER", fresh)
    return fresh


@pytest.fixture
def app(
    portal_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Any:  # noqa: ANN401  # the FastAPI application
    """Load the application with chat and search connected.

    Args:
        portal_env: Required portal settings.
        monkeypatch: Pytest monkeypatch fixture.
        tmp_path: Per-test directory.

    Returns:
        Any: The application.
    """
    del portal_env
    connect_search(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "http://chat.test")
    monkeypatch.setenv("LLM_API_KEY", random_key())
    monkeypatch.setenv("CHAT_INSTRUCTIONS_PATH", str(write_instructions(tmp_path)))
    return importlib.reload(importlib.import_module("app.main")).app


@pytest.fixture
def searcher(monkeypatch: pytest.MonkeyPatch) -> FakeSearcher:
    """Route search to a fake with one document result.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        FakeSearcher: The fake.
    """
    fake = FakeSearcher(results=(doc_result("Distributions are made quarterly."),))
    monkeypatch.setattr(chat_route, "build_search_service", lambda: fake)
    return fake


class Model:
    """A model service whose answer the test releases, or never does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked = asyncio.Event()
        self.answer = asyncio.Event()
        self.calls = 0
        self.cancelled = 0
        self.before_answering: Callable[[], None] = lambda: None

        def build(connection: ChatConnection) -> ChatClient:
            return ChatClient(connection, transport=httpx.MockTransport(self._handle))

        monkeypatch.setattr(chat_route, "build_chat_client", build)

    async def _handle(self, _request: httpx.Request) -> httpx.Response:
        self.calls += 1
        self.asked.set()
        try:
            await self.answer.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.before_answering()
        return httpx.Response(200, json=chat_answer(ANSWER))


class Browser:
    """One ``POST /chat/ask`` whose connection the test can drop."""

    def __init__(self, app: Any, headers: dict[str, str]) -> None:  # noqa: ANN401
        body = urlencode({"question": QUESTION}).encode()
        self.gone = asyncio.Event()
        self.sent: list[dict[str, Any]] = []
        self.on_send: Callable[[dict[str, Any]], None] = lambda _message: None
        self._unread = [{"type": "http.request", "body": body, "more_body": False}]
        sent_headers = {
            "host": "test",
            "content-type": "application/x-www-form-urlencoded",
            "content-length": str(len(body)),
            "hx-request": "true",
            **headers,
        }
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/chat/ask",
            "raw_path": b"/chat/ask",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (k.lower().encode(), v.encode()) for k, v in sent_headers.items()
            ],
            "client": ("127.0.0.1", 40000),
            "server": ("test", 80),
        }
        call: Awaitable[None] = app(scope, self._receive, self._send)
        self.request = asyncio.ensure_future(call)

    async def _receive(self) -> dict[str, Any]:
        if self._unread:
            return self._unread.pop(0)
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict[str, Any]) -> None:
        self.on_send(message)
        self.sent.append(message)

    @property
    def body(self) -> str:
        """The response body sent so far."""
        return b"".join(m.get("body", b"") for m in self.sent).decode()

    async def finished(self) -> None:
        """Wait for the application to finish with the request."""
        await asyncio.wait_for(asyncio.shield(self.request), timeout=5)


async def _all_model_slots_are_free() -> bool:
    gate = CHAT_GATE.semaphore()
    taken = 0
    try:
        for _ in range(CHAT_SLOTS):
            await asyncio.wait_for(gate.acquire(), timeout=1)
            taken += 1
    except TimeoutError:
        return False
    finally:
        for _ in range(taken):
            gate.release()
    return True


async def _until(condition: Callable[[], object]) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("the condition was never met")


async def test_leaving_during_the_model_call_stops_it_and_frees_both_slots(
    app: Any,  # noqa: ANN401
    admin_headers: dict[str, str],
    searcher: FakeSearcher,
    limiter: ChatLimiter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person can come back and ask again at once."""
    del searcher
    model = Model(monkeypatch)
    before = asyncio.all_tasks()
    first = Browser(app, admin_headers)
    await asyncio.wait_for(model.asked.wait(), timeout=5)
    assert limiter.in_flight_count == 1
    with capture_logs() as logs:
        first.gone.set()
        await first.finished()
    assert model.cancelled == 1
    assert limiter.in_flight_count == 0
    assert await _all_model_slots_are_free()
    assert asyncio.all_tasks() - before - {first.request} == set()
    abandoned = [e for e in logs if e["event"] == "chat_abandoned"]
    assert len(abandoned) == 1
    assert set(abandoned[0]) == {"event", "log_level", "elapsed_ms"}
    model.answer.set()
    again = Browser(app, admin_headers)
    await again.finished()
    assert ANSWER in again.body
    assert MSG_BUSY not in again.body


async def test_a_question_left_behind_still_counts(
    app: Any,  # noqa: ANN401
    admin_headers: dict[str, str],
    searcher: FakeSearcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It did work, so it uses one of the minute's questions."""
    del searcher
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "2")
    model = Model(monkeypatch)
    first = Browser(app, admin_headers)
    await asyncio.wait_for(model.asked.wait(), timeout=5)
    first.gone.set()
    await first.finished()
    model.answer.set()
    second = Browser(app, admin_headers)
    await second.finished()
    third = Browser(app, admin_headers)
    await third.finished()
    assert ANSWER in second.body
    assert third.sent[0]["status"] == 429


async def test_leaving_while_waiting_for_a_model_slot_takes_none(
    app: Any,  # noqa: ANN401
    admin_headers: dict[str, str],
    searcher: FakeSearcher,
    limiter: ChatLimiter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Other people hold both slots; the one who left must not get one later."""
    model = Model(monkeypatch)
    gate = CHAT_GATE.semaphore()
    for _ in range(CHAT_SLOTS):
        await gate.acquire()
    try:
        browser = Browser(app, admin_headers)
        await _until(lambda: searcher.closed)
        await asyncio.sleep(0.05)
        browser.gone.set()
        await browser.finished()
    finally:
        for _ in range(CHAT_SLOTS):
            gate.release()
    assert model.calls == 0
    assert limiter.in_flight_count == 0
    assert await _all_model_slots_are_free()


class _SlowThreadSearcher(FakeSearcher):
    """Searches in a worker thread, which cancellation cannot interrupt."""

    def __init__(self) -> None:
        super().__init__(results=(doc_result("Passage."),))
        self.started = threading.Event()
        self.proceed = threading.Event()

    async def search_async(self, request: SearchRequest) -> SearchResponse:
        def wait() -> None:
            self.started.set()
            self.proceed.wait(timeout=5)

        await anyio.to_thread.run_sync(wait)
        return await super().search_async(request)


async def test_leaving_during_the_search_never_asks_the_model(
    app: Any,  # noqa: ANN401
    admin_headers: dict[str, str],
    limiter: ChatLimiter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The search thread runs out, is closed, and nothing more is started."""
    slow = _SlowThreadSearcher()
    monkeypatch.setattr(chat_route, "build_search_service", lambda: slow)
    model = Model(monkeypatch)
    browser = Browser(app, admin_headers)
    await _until(slow.started.is_set)
    browser.gone.set()
    await asyncio.sleep(0.05)
    slow.proceed.set()
    await browser.finished()
    assert model.calls == 0
    assert slow.closed == 1
    assert limiter.in_flight_count == 0


@pytest.mark.parametrize("moment", ["as-the-answer-arrives", "while-it-is-sent"])
async def test_leaving_once_the_answer_is_ready_is_harmless(  # noqa: PLR0913, PLR0917  # fixtures
    app: Any,  # noqa: ANN401
    admin_headers: dict[str, str],
    searcher: FakeSearcher,
    limiter: ChatLimiter,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    """A drop that races the finished answer leaves nothing held or running."""
    del searcher
    model = Model(monkeypatch)
    model.answer.set()
    before = asyncio.all_tasks()
    browser = Browser(app, admin_headers)
    if moment == "as-the-answer-arrives":
        model.before_answering = browser.gone.set
    else:
        browser.on_send = lambda _message: browser.gone.set()
    await browser.finished()
    assert model.calls == 1
    assert limiter.in_flight_count == 0
    assert await _all_model_slots_are_free()
    assert asyncio.all_tasks() - before - {browser.request} == set()
