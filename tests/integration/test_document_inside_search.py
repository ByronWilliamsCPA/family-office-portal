# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Searching what documents say, from the Documents page (ADR-008).

Search is faked; every name, id and passage is made up. The rules under test:

* The page offers it only when document search is connected, as a plain form
  that works without JavaScript.
* Only family documents are searched, confidentiality comes from the signed-in
  role, and a hit is shown only when the portal's own cache shows that
  document to this role. Names, dates and owners come from the cache.
* A failed, slow or too frequent search is one calm sentence, and the words
  searched for are never logged.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from app import document_search
from app.chat.limits import ChatLimiter, Limits
from app.routes import chat as chat_route
from app.routes import documents as documents_route
from tests.unit.chat_fakes import FakeClock, FakeSearcher, doc_result

if TYPE_CHECKING:
    from pathlib import Path

    from httpx import AsyncClient, Response

    from app.retrieval.search import SearchRequest, SearchResponse

BUTTON = 'formaction="/documents/inside"'
NO_HITS = "No documents were found. Try other words, or look in the folders."
CLOSEST = (
    "These documents come closest to what you typed. They may not use the same words."
)


def _connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_BASE_URL", "http://embed.test")
    monkeypatch.setenv("EMBED_API_KEY", secrets.token_urlsafe(16))
    monkeypatch.setenv("EMBEDDING_MODEL", "test-embed-model")
    monkeypatch.setenv("QDRANT_URL", "http://qdrant.test:6333")
    monkeypatch.setenv("QDRANT_API_KEY", secrets.token_urlsafe(16))


@pytest.fixture
def connected(portal_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure the embedding service and Qdrant."""
    del portal_env
    _connect(monkeypatch)


@pytest.fixture
def clock() -> FakeClock:
    """Return the clock the search limiter reads."""
    return FakeClock()


@pytest.fixture(autouse=True)
def limiter(clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> ChatLimiter:
    """Give every test a fresh search limiter on a fake clock."""
    fresh = ChatLimiter(clock=clock)
    monkeypatch.setattr(document_search, "LIMITER", fresh)
    monkeypatch.setattr(document_search, "_running", {})
    return fresh


def _use(monkeypatch: pytest.MonkeyPatch, searcher: FakeSearcher | None) -> None:
    monkeypatch.setattr(documents_route, "build_search_service", lambda: searcher)


@pytest.fixture
def library(portal_env: dict[str, str], tmp_db_path: Path) -> None:
    """Cache two visible documents, one confidential one, and their owner."""
    del portal_env
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        conn.execute(
            "INSERT INTO entities (id, name, type, fetched_at) VALUES "
            "('ent-alder', 'Alder Holdings LLC', 'llc', '2026-10-01')"
        )
        conn.executemany(
            "INSERT INTO documents (id, name, category, entity_id, document_date, "
            "is_confidential, fetched_at) VALUES (?, ?, 'LLCs', ?, ?, ?, ?)",
            [
                ("doc-1", "Alder Agreement.pdf", "ent-alder", "2025-03-04", 0,
                 "2026-10-01"),
                ("doc-2", "Loose Note.pdf", None, None, 0, "2026-10-01"),
                ("doc-s", "Sealed Memo.pdf", "ent-alder", None, 1, "2026-10-01"),
            ],
        )  # fmt: skip
        conn.commit()


HITS = (
    doc_result("Distributions are made every quarter.", pages=(4, 5)),
    doc_result("A later passage of the same file.", pages=(9, 9)),
    doc_result("A short loose note.", document_id="doc-2", pages=(None, None)),
    doc_result("Sealed words.", document_id="doc-s", title="Payload title"),
    doc_result("Deleted words.", document_id="doc-gone"),
    doc_result("Words with no document.", document_id=None),
)


async def _get(
    client: AsyncClient,
    query: str = "quarterly payments",
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    async with client as ac:
        return await ac.get(
            "/documents/inside", params={"q": query}, headers=headers or {}
        )


def _items(html: str) -> list[str]:
    """Return the visible text of each result."""
    body = html.split('id="inside-results"', 1)[-1]
    rows = re.findall(r"<li[^>]*>(.*?)</li>", body, flags=re.DOTALL)
    return [" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in rows]


# --------------------------------------------------------------------------- #
# Offering it
# --------------------------------------------------------------------------- #


@pytest.mark.usefixtures("connected")
async def test_documents_page_offers_the_search_when_connected(
    client: AsyncClient,
) -> None:
    """One box, two buttons; Enter still searches by name."""
    async with client as ac:
        response = await ac.get("/documents")
    form = response.text.split('id="document-search-form"')[1].split("</form>")[0]
    assert BUTTON in form
    assert "Search inside documents" in form
    # The first submit button is the one Enter presses.
    assert form.index("Find by name") < form.index(BUTTON)


async def test_documents_page_hides_the_search_when_not_connected(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no search stack there is nothing extra on the page."""
    monkeypatch.delenv("QDRANT_URL", raising=False)
    async with client as ac:
        response = await ac.get("/documents")
    assert "/documents/inside" not in response.text
    assert "Find by name" not in response.text


@pytest.mark.parametrize("missing", ["QDRANT_URL", "BACKEND_LLC_MANAGER_URL"])
@pytest.mark.usefixtures("connected")
async def test_a_direct_visit_when_not_connected_says_so(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """A bookmarked address shows the plain sentence and searches nothing."""
    searcher = FakeSearcher(results=HITS)
    _use(monkeypatch, searcher)
    monkeypatch.delenv(missing)
    response = await _get(client)
    assert response.status_code == 200
    assert "Not connected yet" in response.text
    assert searcher.requests == []


@pytest.mark.usefixtures("connected")
async def test_an_empty_search_shows_the_form_and_uses_nothing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, limiter: ChatLimiter
) -> None:
    """Blank words run no search and use no quota."""
    searcher = FakeSearcher(results=HITS)
    _use(monkeypatch, searcher)
    response = await _get(client, "   ")
    assert response.status_code == 200
    assert 'action="/documents/inside"' in response.text
    assert searcher.requests == []
    assert limiter.tracked_users == 0


@pytest.mark.usefixtures("connected")
async def test_the_page_stays_in_the_documents_section(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still five sections, with Documents marked, and a way back."""
    _use(monkeypatch, FakeSearcher())
    response = await _get(client)
    main_nav = response.text.split('aria-label="Main"')[1].split("</nav>")[0]
    assert main_nav.count("<li>") == 5
    assert re.search(r'href="/documents"[^>]*aria-current="page"', main_nav)
    assert "Back to all documents" in response.text


# --------------------------------------------------------------------------- #
# What is searched and what is shown
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.usefixtures("connected", "library")
async def test_only_family_documents_are_searched_for_the_callers_role(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    viewer_headers: dict[str, str],
    admin: bool,  # noqa: FBT001  # parametrized role
) -> None:
    """The role decides confidentiality; nothing in the address can."""
    searcher = FakeSearcher(results=HITS)
    _use(monkeypatch, searcher)
    async with client as ac:
        await ac.get(
            "/documents/inside",
            params={"q": "quarterly payments", "include_confidential": "true"},
            headers={} if admin else viewer_headers,
        )
    (request,) = searcher.requests
    assert request.collections == ("family-docs",)
    assert request.include_confidential is admin
    assert request.query == "quarterly payments"
    assert request.entity_ids is None
    assert searcher.closed == 1


@pytest.mark.usefixtures("connected", "library")
async def test_results_show_the_portals_name_page_date_owner_and_words(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    viewer_headers: dict[str, str],
) -> None:
    """One entry per document, taken from its best passage."""
    _use(monkeypatch, FakeSearcher(results=HITS))
    response = await _get(client, headers=viewer_headers)
    assert response.status_code == 200
    assert CLOSEST in response.text
    first, second = _items(response.text)
    assert "Alder Agreement.pdf" in first
    assert "Page 4" in first
    assert "March 4, 2025" in first
    assert "Alder Holdings LLC" in first
    assert "Distributions are made every quarter." in first
    assert "A later passage" not in response.text
    assert 'href="/documents/doc-1/preview#page=4"' in response.text
    assert "Loose Note.pdf" in second
    assert "Page" not in second
    assert 'href="/documents/doc-2/preview"' in response.text
    # The index's own title and ids are never shown.
    assert "Operating Agreement" not in response.text
    assert "entity-secret-id" not in response.text


@pytest.mark.usefixtures("connected", "library")
async def test_a_viewer_never_sees_a_passage_the_cache_hides(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    viewer_headers: dict[str, str],
) -> None:
    """The index may be behind: the portal's own rule decides."""
    _use(monkeypatch, FakeSearcher(results=HITS))
    response = await _get(client, headers=viewer_headers)
    for hidden in ("Sealed", "doc-s", "Deleted words", "doc-gone", "no document"):
        assert hidden not in response.text


@pytest.mark.usefixtures("connected", "library")
async def test_an_admin_sees_confidential_hits_but_not_deleted_documents(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document the portal no longer holds is shown to nobody."""
    _use(monkeypatch, FakeSearcher(results=HITS))
    response = await _get(client)
    assert "Sealed Memo.pdf" in response.text
    assert "Sealed words." in response.text
    assert "Payload title" not in response.text
    assert "Deleted words" not in response.text


@pytest.mark.usefixtures("connected", "library")
async def test_hidden_hits_read_the_same_as_no_hits(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    viewer_headers: dict[str, str],
) -> None:
    """A Viewer cannot learn that something confidential matched."""
    _use(monkeypatch, FakeSearcher(results=(HITS[3],)))
    async with client as ac:
        hidden = await ac.get(
            "/documents/inside", params={"q": "memo"}, headers=viewer_headers
        )
        _use(monkeypatch, FakeSearcher(results=()))
        nothing = await ac.get(
            "/documents/inside", params={"q": "memo"}, headers=viewer_headers
        )
    assert NO_HITS in hidden.text
    assert hidden.text == nothing.text


@pytest.mark.usefixtures("connected", "library")
async def test_passage_text_and_typed_words_are_escaped(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither a document nor the address can put markup on the page."""
    nasty = '<script>alert(1)</script> <img src=x onerror="alert(2)"> payments'
    _use(monkeypatch, FakeSearcher(results=(doc_result(nasty),)))
    response = await _get(client, '"><script>alert(3)</script>')
    assert "<script>alert" not in response.text
    assert "<img src=x" not in response.text
    assert "&lt;script&gt;alert(1)" in response.text


@pytest.mark.parametrize(
    ("text", "query", "expected"),
    [
        ("Short text.", "anything", "Short text."),
        (
            (
                "## Article 3\n\n| Name | Share |\n|---|---|\n"
                "**Bold** words <!-- image -->"
            ),
            "share",
            "Article 3 Name Share Bold words",
        ),
        ("word " * 100, "zzzz", ("word " * 48).strip() + " ..."),
    ],
)
def test_excerpts_are_short_plain_words(text: str, query: str, expected: str) -> None:
    """Layout marks go and a long passage is cut between words."""
    assert document_search.excerpt(text, query) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Account ****6789",
        "SSN ***-**-6789 and ***-**-1234",
        "Card XXXX-XXXX-6789",
        "Fee is 3*4 dollars",
        "Policy #100234, unit #4",
        "#1 priority is the roof",
        "Signed: ________ Date: ________",
        "Accounts **6789 and **1234",
    ],
)
def test_excerpts_keep_what_the_document_says(text: str) -> None:
    """Marks that are part of the words are not layout."""
    assert document_search.excerpt(text, "zzzz") == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("  ### Schedule A", "Schedule A"),
        ("__Term__ of the **Trust**: ten years", "Term of the Trust: ten years"),
        ("|**Total**|9|\n| :--- | ---: |\nBelow\n---\nEnd", "Total 9 Below End"),
    ],
)
def test_excerpts_drop_layout_marks(text: str, expected: str) -> None:
    """Headings, bold pairs and table rules are layout."""
    assert document_search.excerpt(text, "zzzz") == expected


@pytest.mark.parametrize(
    "number",
    [
        "123-45-6789",  # social security or taxpayer number
        "123-45-\n6789",  # the same, wrapped by the text extraction
        "123\u201345\u20136789",  # the same, with the dashes a PDF may use
        "12-3456789",  # employer number
        "021000021",  # routing number
        "000123456789",  # account number
        "12345678",
        "**123456789**",
    ],
)
def test_excerpts_hide_identifying_numbers(number: str) -> None:
    """A results list shows no tax, social security or account number."""
    shown = document_search.excerpt(f"Number {number} on file.", number)
    assert shown == "Number [number hidden] on file."


@pytest.mark.parametrize(
    "text",
    [
        "Signed 2025-03-04, again 03/04/2025 and March 4, 2025.",
        "A total of $1,234,567.00 for 12,345,678 units.",
        "Call 555-123-4567 or write to ZIP 12345-6789.",
        "Invoice 1234567 from 2019-2024.",
    ],
)
def test_excerpts_keep_dates_amounts_and_short_numbers(text: str) -> None:
    """Only identifier shapes are hidden."""
    assert document_search.excerpt(text, "zzzz") == text


def test_a_cut_excerpt_never_shows_part_of_a_number() -> None:
    """Numbers are hidden before the passage is cut to length."""
    for lead in range(40, 50):
        shown = document_search.excerpt(
            "word " * lead + "123-45-6789 " + "word " * 40, "zzzz"
        )
        assert not re.search(r"\d", shown)


@pytest.mark.usefixtures("connected", "library")
async def test_a_result_row_shows_no_identifying_number(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    viewer_headers: dict[str, str],
) -> None:
    """The page itself, as a family member gets it."""
    passage = (
        "Employer number 12-3456789. Partner SSN 123-45-6789. "
        "Bank account 4321 routing 021000021."
    )
    _use(monkeypatch, FakeSearcher(results=(doc_result(passage),)))
    response = await _get(client, "partner", headers=viewer_headers)
    (row,) = _items(response.text)
    assert "Partner SSN [number hidden]." in row
    assert "Bank account 4321" in row
    for number in ("12-3456789", "123-45-6789", "021000021"):
        assert number not in response.text


def test_an_excerpt_starts_near_the_words_searched_for() -> None:
    """A match deep in a passage is what gets shown."""
    text = "opening " * 80 + "the trustee may distribute income " + "closing " * 80
    shown = document_search.excerpt(text, "what may the trustee distribute")
    assert shown.startswith("... ")
    assert shown.endswith(" ...")
    assert "may distribute income" in shown
    assert len(shown) <= document_search.EXCERPT_CHARS + len("...  ...")


# --------------------------------------------------------------------------- #
# Failures, speed and limits
# --------------------------------------------------------------------------- #


@pytest.mark.usefixtures("connected", "library")
async def test_a_failed_search_is_one_calm_sentence(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No error page and no service detail."""
    searcher = FakeSearcher(fail=True)
    _use(monkeypatch, searcher)
    response = await _get(client)
    assert response.status_code == 200
    assert document_search.MSG_FAILED in response.text
    assert "Qdrant" not in response.text
    assert searcher.closed == 1


@pytest.mark.usefixtures("connected", "library")
async def test_a_search_that_cannot_start_is_one_calm_sentence(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that fails to build reads like any other failed search."""

    def broken() -> FakeSearcher:
        msg = "secret-host refused"
        raise OSError(msg)

    monkeypatch.setattr(documents_route, "build_search_service", broken)
    with capture_logs() as logs:
        response = await _get(client)
    assert response.status_code == 200
    assert document_search.MSG_FAILED in response.text
    assert "secret-host" not in response.text + str(logs)


@dataclass
class SlowSearcher(FakeSearcher):
    """A search that waits until the test lets it finish."""

    gate: asyncio.Event = field(default_factory=asyncio.Event)

    async def search_async(self, request: SearchRequest) -> SearchResponse:
        """Wait for the gate, then answer as usual."""
        await self.gate.wait()
        return await super().search_async(request)


@pytest.mark.usefixtures("connected", "library")
async def test_a_slow_search_says_so_and_holds_the_turn_until_it_ends(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    limiter: ChatLimiter,
) -> None:
    """The page does not hang, and one person cannot stack searches."""
    searcher = SlowSearcher(results=HITS)
    _use(monkeypatch, searcher)
    monkeypatch.setattr(document_search, "DEADLINE_SECONDS", 0.05)
    async with client as ac:
        slow = await ac.get("/documents/inside", params={"q": "one"})
        second = await ac.get("/documents/inside", params={"q": "two"})
        assert limiter.in_flight_count == 1
        searcher.gate.set()
        for _ in range(100):
            if not limiter.in_flight_count:
                break
            await asyncio.sleep(0.01)
        third = await ac.get("/documents/inside", params={"q": "three"})
    assert slow.status_code == 200
    assert document_search.MSG_SLOW in slow.text
    assert second.status_code == 429
    assert document_search.MSG_BUSY in second.text
    assert int(second.headers["retry-after"]) >= 1
    assert "Alder Agreement.pdf" in third.text
    assert searcher.closed == 2
    assert [r.query for r in searcher.requests] == ["one", "three"]


@pytest.mark.usefixtures("connected", "library")
async def test_pressing_the_button_twice_runs_one_search(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    limiter: ChatLimiter,
) -> None:
    """The browser shows the second answer, so it must not be a refusal."""
    searcher = SlowSearcher(results=HITS)
    _use(monkeypatch, searcher)
    monkeypatch.setattr(document_search, "SEARCH_LIMITS", Limits(1, 1))
    async with client as ac:
        presses = [
            asyncio.ensure_future(ac.get("/documents/inside", params={"q": "one"}))
            for _ in range(2)
        ]
        await asyncio.sleep(0.1)
        searcher.gate.set()
        answers = await asyncio.gather(*presses)
    for answer in answers:
        assert answer.status_code == 200
        assert "Alder Agreement.pdf" in answer.text
    assert len(searcher.requests) == 1
    assert limiter.in_flight_count == 0


@pytest.mark.usefixtures("connected", "library")
async def test_searches_are_limited_apart_from_questions(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    viewer_headers: dict[str, str],
) -> None:
    """Each person has their own search quota, and it is not the chat quota."""
    searcher = FakeSearcher(results=HITS)
    _use(monkeypatch, searcher)
    monkeypatch.setattr(document_search, "SEARCH_LIMITS", Limits(2, 3))
    questions = ChatLimiter(clock=clock)
    monkeypatch.setattr(chat_route, "LIMITER", questions)
    async with client as ac:

        async def search(headers: dict[str, str] | None = None) -> Response:
            return await ac.get(
                "/documents/inside", params={"q": "memo"}, headers=headers or {}
            )

        assert (await search()).status_code == 200
        assert (await search()).status_code == 200
        refused = await search()
        other = await search(viewer_headers)
        clock.advance(61)
        assert (await search()).status_code == 200
        clock.advance(61)
        hourly = await search()
    assert refused.status_code == 429
    assert document_search.MSG_TOO_FAST in refused.text
    assert 'value="memo"' in refused.text
    assert other.status_code == 200
    assert hourly.status_code == 429
    assert "Please try again in about 58 minutes." in hourly.text
    assert len(searcher.requests) == 4
    assert questions.tracked_users == 0


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.usefixtures("connected", "library")
async def test_the_words_searched_for_are_never_logged(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    fail: bool,  # noqa: FBT001  # parametrized outcome
) -> None:
    """Logs carry counts and timings only: no query, name or passage."""
    _use(monkeypatch, FakeSearcher(results=HITS, fail=fail))
    with capture_logs() as logs:
        await _get(client, "zebrawordxyz")
    logged = str(logs)
    assert "document_search_finished" in logged or "document_search_failed" in logged
    for private in ("zebrawordxyz", "Alder", "quarter", "Sealed"):
        assert private not in logged


@pytest.mark.usefixtures("connected")
async def test_an_over_long_search_is_refused_before_searching(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The box allows 200 characters, and so does the address."""
    searcher = FakeSearcher()
    _use(monkeypatch, searcher)
    response = await _get(client, "a" * 201)
    assert response.status_code == 422
    assert searcher.requests == []


@pytest.mark.usefixtures("connected", "library")
async def test_a_search_that_turns_out_unconfigured_costs_nothing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, limiter: ChatLimiter
) -> None:
    """No work was done, so the quota is given back."""
    _use(monkeypatch, None)
    monkeypatch.setattr(document_search, "SEARCH_LIMITS", Limits(1, 1))
    async with client as ac:
        first = await ac.get("/documents/inside", params={"q": "one"})
        second = await ac.get("/documents/inside", params={"q": "two"})
    for response in (first, second):
        assert response.status_code == 200
        assert "Not connected yet" in response.text
    assert limiter.in_flight_count == 0


async def test_a_dropped_request_frees_the_turn_only_when_the_search_ends(
    limiter: ChatLimiter,
) -> None:
    """A client that goes away cannot be used to stack searches."""
    searcher = SlowSearcher(results=())
    waiting = asyncio.ensure_future(
        document_search.search_inside(
            "one",
            include_confidential=False,
            user="someone",
            factory=lambda: searcher,
        )
    )
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert limiter.in_flight_count == 1
    searcher.gate.set()
    for _ in range(100):
        if not limiter.in_flight_count:
            break
        await asyncio.sleep(0.01)
    assert limiter.in_flight_count == 0
    assert searcher.closed == 1
