# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Search what documents say, for the Documents page (ADR-008, amended).

``search_inside`` runs one search of the family documents, then shows only
documents the portal's own cache lets this user see, under the cache's name,
date and owner. The index supplies the page number and the passage, nothing
else.

Embedding a query costs CPU on a shared service, so each person has a quota
and one search at a time, counted apart from their questions. Asking again for
the search already running (a second press of the button) waits for that one
and costs nothing. A search that takes longer than ``DEADLINE_SECONDS`` is
answered with a sentence instead of a page that hangs; it keeps running, and
keeps the person's one turn, until its own request timeouts end it.

Logs carry counts and timings only: never the words searched for, a document
name or passage text.

#ASSUME: security: identifying numbers in passages are written in the usual
shapes (social security or taxpayer number, employer number, or a run of
eight or more digits), so ``excerpt`` hides them. A number grouped another
way is still shown in the excerpt. #VERIFY: during the test session, search
for words found on tax forms and bank letters and read the excerpts.

#CRITICAL: security: a Viewer must never see a passage from a document the
portal hides from them, even when the index still has it as open. #VERIFY:
tests/integration/test_document_inside_search.py
::test_a_viewer_never_sees_a_passage_the_cache_hides.
#ASSUME: timing: a warm search takes about two seconds, well inside
``DEADLINE_SECONDS``. #VERIFY: search from the deployed portal, also while an
indexing run is embedding, and read ``elapsed_ms`` from
``document_search_finished``.
#ASSUME: the portal runs one uvicorn worker, so the limits are per person and
not per person per worker (as for ``app.chat.limits``). #VERIFY the
deployment keeps ``--workers 1``.
"""

from __future__ import annotations

import asyncio
import functools
import math
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
import anyio.to_thread
import structlog

from app import cache
from app.chat.limits import MINUTE_SECONDS, ChatLimiter, Limits, Refusal, Ticket
from app.retrieval.qdrant_store import FAMILY_DOCS_COLLECTION
from app.retrieval.search import DocumentCitation, SearchRequest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.retrieval.search import SearchResponse, SearchResult, SearchService

logger = structlog.get_logger(__name__)

SEARCH_LIMITS = Limits(per_minute=10, per_hour=100)
# A second instance of the question limiter, so a search never uses up someone's
# questions, nor a question their searches.
LIMITER = ChatLimiter()
DEADLINE_SECONDS = 15.0
EXCERPT_CHARS = 240
# Characters of context kept before the matched word.
_LEAD_CHARS = 60
# Shorter words ("the", "may") match almost any passage, so they do not decide
# where an excerpt starts.
_MIN_ANCHOR_CHARS = 4

MSG_FAILED = (
    "Searching inside documents is not working right now. "
    "You can still find a document by its name."
)
MSG_SLOW = (
    "Searching inside documents is taking too long. Please try again in a minute."
)
MSG_BUSY = "Your last search is still running. Please wait a moment and try again."
MSG_TOO_FAST = (
    "You have searched several times very quickly. Please wait a minute and try again."
)

# Layout left by the text extraction. Only marks in layout positions go: a lone
# ``*``, ``#`` or run of ``_`` is part of what the document says (a masked
# number, a footnote mark, a blank to sign on).
_COMMENTS = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING_MARKS = re.compile(r"^[ \t]*#{1,6}(?=[ \t]|$)", re.MULTILINE)
_RULE_ROWS = re.compile(r"^(?=.*---)[|: \t\r-]+$", re.MULTILINE)
# ``**words**`` or ``__words__``. The marks must hug words from outside as well
# as inside, so two masked numbers on one line are not read as a pair.
_BOLD = re.compile(
    r"(?<![^\s(\[\"'|])(\*\*|__)(?=[^\s*_-])(.+?)(?<=[^\s*_-])\1(?![\w*])"
)
# A hyphen or dash, also where a line wrapped beside it.
_DASH = r"\s?[-\u2010-\u2013\u2212]\s?"
# Numbers that identify a person, a business or an account. A list of results
# is read at a glance, so these are left to the document itself.
_IDENTIFIERS = re.compile(
    rf"(?<!\d)(?:\d{{3}}{_DASH}\d{{2}}{_DASH}\d{{4}}|\d{{2}}{_DASH}\d{{7}}|\d{{8,}})(?!\d)"
)
HIDDEN_NUMBER = "[number hidden]"

_Task = asyncio.Task["SearchResponse | None"]
# The search each person has running. It is also the reference that keeps a
# task alive after its request has gone.
_running: dict[str, tuple[SearchRequest, _Task]] = {}


@dataclass(frozen=True)
class Passage:
    """One document found, with the passage that matched best.

    Attributes:
        document_id (str): Portal document id, for the link.
        name (str): The portal's name for the document.
        owner (str | None): Owning entity's name, if the cache has one.
        document_date (str | None): The portal's date for the document.
        page (int | None): Page the passage starts on, if known.
        excerpt (str): Short plain text from the passage.
    """

    document_id: str
    name: str
    owner: str | None
    document_date: str | None
    page: int | None
    excerpt: str


@dataclass(frozen=True)
class InsideResults:
    """What the page shows for one search.

    Attributes:
        passages (tuple[Passage, ...]): Documents found, closest first.
        problem (str | None): A plain sentence instead of results.
        connected (bool): False when search turned out not to be configured.
        retry_after (int | None): Seconds to wait, set only when the person's
            limit refused the search.
    """

    passages: tuple[Passage, ...] = ()
    problem: str | None = None
    connected: bool = True
    retry_after: int | None = None


def excerpt(text: str, query: str) -> str:
    """Return a short plain piece of a passage, near a word searched for.

    Args:
        text (str): Passage text from the index.
        query (str): The words searched for.

    Returns:
        str: At most ``EXCERPT_CHARS`` characters cut between words, with
        ``...`` where text was left out and identifying numbers replaced by
        ``HIDDEN_NUMBER``. Still unescaped; the template escapes it.
    """
    laid_out = _HEADING_MARKS.sub(" ", _COMMENTS.sub(" ", text))
    laid_out = _BOLD.sub(r"\2", _RULE_ROWS.sub(" ", laid_out))
    # Hidden before the cut, so no excerpt can end in part of a number.
    plain = _IDENTIFIERS.sub(
        HIDDEN_NUMBER, " ".join(laid_out.replace("|", " ").split())
    )
    start = 0
    for word in sorted(query.split(), key=len, reverse=True):
        if len(word) < _MIN_ANCHOR_CHARS:
            break
        found = re.search(re.escape(word), plain, re.IGNORECASE)
        if found:
            start = found.start()
            break
    before = ""
    if start > _LEAD_CHARS:
        space = plain.find(" ", start - _LEAD_CHARS, start)
        plain = plain[space + 1 if space >= 0 else start :]
        before = "... "
    if len(plain) <= EXCERPT_CHARS:
        return before + plain
    space = plain.rfind(" ", 0, EXCERPT_CHARS + 1)
    return before + plain[: space if space > 0 else EXCERPT_CHARS] + " ..."


def _refusal_message(refusal: Refusal) -> str:
    if refusal.reason == "in_flight":
        return MSG_BUSY
    if refusal.reason == "per_minute":
        return MSG_TOO_FAST
    minutes = max(1, math.ceil(refusal.retry_after / MINUTE_SECONDS))
    unit = "minute" if minutes == 1 else "minutes"
    return (
        "You have reached the number of searches allowed in one hour. "
        f"Please try again in about {minutes} {unit}."
    )


def _close_quietly(searcher: SearchService) -> None:
    try:
        searcher.close()
    except Exception as exc:  # noqa: BLE001  # a close failure must not mask the result
        logger.warning("document_search_close_failed", error_type=type(exc).__name__)


async def _run(
    factory: Callable[[], SearchService | None], request: SearchRequest
) -> SearchResponse | None:
    # Building the service creates a Qdrant client, which may contact the
    # server; keep that off the event loop.
    searcher = await anyio.to_thread.run_sync(factory)
    if searcher is None:
        return None
    try:
        return await searcher.search_async(request)
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(_close_quietly, searcher)


def _finish(user: str, ticket: Ticket, task: _Task) -> None:
    """Free the person's turn when the search itself ends, however it ends.

    Args:
        user (str): Whose search it was.
        ticket (Ticket): The person's limiter ticket.
        task (_Task): The finished search.
    """
    ticket.release()
    entry = _running.get(user)
    if entry is not None and entry[1] is task:
        del _running[user]
    # Mark a late failure as seen; asyncio would otherwise log it with a
    # traceback when the task is dropped.
    if not task.cancelled():
        task.exception()


def _start(
    factory: Callable[[], SearchService | None], request: SearchRequest, user: str
) -> tuple[_Task, Ticket | None] | Refusal:
    """Return the person's search task for this request, starting it if needed.

    Args:
        factory (Callable[[], SearchService | None]): Builds the search service.
        request (SearchRequest): What to search for.
        user (str): Whose search it is.

    Returns:
        tuple[_Task, Ticket | None] | Refusal: The task, with the ticket when
        this call started it, or why the person's limit refused it.
    """
    entry = _running.get(user)
    if entry is not None and entry[0] == request:
        return entry[1], None
    ticket = LIMITER.acquire(user, SEARCH_LIMITS)
    if isinstance(ticket, Refusal):
        return ticket
    task = asyncio.ensure_future(_run(factory, request))
    _running[user] = (request, task)
    task.add_done_callback(functools.partial(_finish, user, ticket))
    return task, ticket


async def _visible_passages(
    results: Sequence[SearchResult], query: str, *, include_confidential: bool
) -> tuple[Passage, ...]:
    """Turn hits into one entry per document this user may open.

    Args:
        results (Sequence[SearchResult]): Search results, best first.
        query (str): The words searched for, to place each excerpt.
        include_confidential (bool): True for the Admin role.

    Returns:
        tuple[Passage, ...]: In the order of each document's best hit. A hit
        whose document the cache does not show to this role is left out.
    """
    owners = await cache.get_entity_names()
    seen: set[str] = set()
    passages: list[Passage] = []
    for result in results:
        citation = result.citation
        if not isinstance(citation, DocumentCitation) or not citation.document_id:
            continue
        if citation.document_id in seen:
            continue
        seen.add(citation.document_id)
        row = await cache.get_document(
            citation.document_id, include_confidential=include_confidential
        )
        if row is None:
            continue
        page = citation.page_start
        passages.append(
            Passage(
                document_id=str(row["id"]),
                name=str(row["name"]),
                owner=owners.get(str(row["entity_id"])),
                document_date=row["document_date"],
                page=page if page is not None and page >= 1 else None,
                excerpt=excerpt(result.text, query),
            )
        )
    return tuple(passages)


async def search_inside(
    query: str,
    *,
    include_confidential: bool,
    user: str,
    factory: Callable[[], SearchService | None],
) -> InsideResults:
    """Search the family documents' text for one signed-in person.

    Args:
        query (str): Words or a question; not blank. Never logged.
        include_confidential (bool): True only for the Admin role; set from
            the signed-in role, never from the request.
        user (str): Signed-in username, the key of the person's limit.
        factory (Callable[[], SearchService | None]): Builds the search
            service, or returns None when search is not configured.

    Returns:
        InsideResults: Documents found, or the sentence to show instead.
    """
    request = SearchRequest(
        query,
        include_confidential=include_confidential,
        collections=(FAMILY_DOCS_COLLECTION,),
    )
    started = time.perf_counter()
    begun = _start(factory, request, user)
    if isinstance(begun, Refusal):
        logger.info(
            "document_search_rate_limited",
            reason=begun.reason,
            retry_after=begun.retry_after,
        )
        return InsideResults(
            problem=_refusal_message(begun), retry_after=begun.retry_after
        )
    task, ticket = begun
    # ``wait`` does not cancel the search when the deadline passes: a thread
    # cannot be stopped, so the turn is kept until it really ends.
    done, _ = await asyncio.wait({task}, timeout=DEADLINE_SECONDS)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    if not done:
        logger.warning("document_search_slow", elapsed_ms=elapsed_ms)
        return InsideResults(problem=MSG_SLOW)
    try:
        response = task.result()
    except Exception as exc:  # noqa: BLE001  # any failure is one calm sentence
        logger.warning("document_search_failed", error_type=type(exc).__name__)
        return InsideResults(problem=MSG_FAILED)
    if response is None:
        if ticket is not None:
            ticket.refund()
        return InsideResults(connected=False)
    passages = await _visible_passages(
        response.results, query, include_confidential=include_confidential
    )
    logger.info(
        "document_search_finished", results=len(passages), elapsed_ms=elapsed_ms
    )
    return InsideResults(passages=passages)
