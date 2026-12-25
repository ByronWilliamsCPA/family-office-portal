# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Documents section routes: folders, searches, preview, and download.

Folders come in two views of the same cached documents: by category and by
entity. Preview and download stream the file from llc-manager on each
request, a bounded exception to the cached-read rule of ADR-003 recorded in
ADR-007. ``/documents/inside`` searches what documents say through the search
stack, another bounded exception (ADR-008). The folder and name search views
read only the SQLite cache.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlencode

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from starlette.responses import Response, StreamingResponse

from app import cache, document_files, document_search
from app.config import BackendConfigError, load_settings
from app.retrieval.search import build_search_service
from app.retrieval.settings import document_search_connected
from app.routes._context import freshness, include_confidential
from app.templating import render

if TYPE_CHECKING:
    import aiosqlite

router = APIRouter(prefix="/documents", tags=["documents"])

logger = structlog.get_logger(__name__)

OptionalSearch = Annotated[
    str | None,
    Query(
        max_length=200,
        description="Optional words to find in names, categories and owners.",
    ),
]
LiveSearch = Annotated[
    str,
    Query(
        max_length=200,
        description=(
            "Words to find in names, categories and owners; empty when the box "
            "was cleared."
        ),
    ),
]


InsideSearch = Annotated[
    str,
    Query(
        max_length=200,
        description=(
            "Words or a question about what a document says; empty shows only "
            "the search box."
        ),
    ),
]


DocumentView = Literal["category", "entity"]
DEFAULT_VIEW: DocumentView = "category"
ViewChoice = Annotated[
    DocumentView,
    Query(description="Group folders by category (default) or by entity."),
]

# The plan's categories, in the plan's order (tech-spec, documents table). Every
# one has a folder even when empty, so the folders never move about.
CATEGORY_FOLDERS: tuple[str, ...] = (
    "Estate Planning",
    "LLCs",
    "Trusts",
    "Tax Returns",
    "Insurance",
    "Personal records",
    "Other",
)

# Folder title for documents whose entity is missing, not cached, or has a
# blank name. An entity id is never shown as a title.
NO_ENTITY = "No entity on file"


@dataclass(frozen=True)
class Folder:
    """One folder of documents on the Documents page.

    Attributes:
        title (str): Category name, entity name, or ``NO_ENTITY``.
        entity_id (str | None): Set only for a folder of a named entity, so
            the page can link to that entity.
        documents (list[aiosqlite.Row]): Documents in the folder.
    """

    title: str
    entity_id: str | None
    documents: list[aiosqlite.Row]


def _group_by_category(documents: list[aiosqlite.Row]) -> list[Folder]:
    """Group visible documents into the plan's category folders.

    Args:
        documents (list[aiosqlite.Row]): Documents the caller may see.

    Returns:
        list[Folder]: Every ``CATEGORY_FOLDERS`` folder in order, empty ones
        included, then a folder for any other stored category so no document
        drops off the page. No folders at all when there are no documents.
    """
    if not documents:
        return []
    groups: dict[str, list[aiosqlite.Row]] = {title: [] for title in CATEGORY_FOLDERS}
    for doc in documents:
        groups.setdefault(str(doc["category"]), []).append(doc)
    others = sorted(set(groups).difference(CATEGORY_FOLDERS))
    return [
        Folder(title, None, groups[title]) for title in (*CATEGORY_FOLDERS, *others)
    ]


def _group_by_entity(
    documents: list[aiosqlite.Row], entities: list[aiosqlite.Row]
) -> list[Folder]:
    """Group visible documents into one folder per named entity.

    Folders come only from the documents passed in, never from the entity
    list, so an entity whose documents are all hidden from the caller gets no
    folder and its name is not revealed. Entities are told apart by id, so two
    entities with one name stay two folders. Documents with no entity, an
    entity that is not cached, or an entity with a blank name share one folder
    that is listed last.

    Args:
        documents (list[aiosqlite.Row]): Documents the caller may see.
        entities (list[aiosqlite.Row]): Cached entities, for their names.

    Returns:
        list[Folder]: Named folders by name, then the no-entity folder.
    """
    names = {
        str(entity["id"]): str(entity["name"]).strip()
        for entity in entities
        if entity["name"] and str(entity["name"]).strip()
    }
    named: dict[str, list[aiosqlite.Row]] = {}
    unlinked: list[aiosqlite.Row] = []
    for doc in documents:
        entity_id = doc["entity_id"]
        if entity_id is not None and str(entity_id) in names:
            named.setdefault(str(entity_id), []).append(doc)
        else:
            unlinked.append(doc)
    folders = [
        Folder(names[entity_id], entity_id, docs)
        for entity_id, docs in sorted(
            named.items(), key=lambda item: (names[item[0]].casefold(), item[0])
        )
    ]
    if unlinked:
        folders.append(Folder(NO_ENTITY, None, unlinked))
    return folders


async def _folders(view: DocumentView, *, admin: bool) -> list[Folder]:
    """Return the folders for one view of the documents the caller may see.

    Args:
        view (DocumentView): ``category`` or ``entity``.
        admin (bool): Whether confidential documents are included.

    Returns:
        list[Folder]: The folders, in display order.
    """
    documents = await cache.get_documents(include_confidential=admin)
    if view == "entity":
        return _group_by_entity(documents, await cache.get_entities())
    return _group_by_category(documents)


async def _name_matches(query: str, *, admin: bool) -> dict[str, Any]:
    """Return the name search results and whether the list was cut off.

    Args:
        query (str): Search text without surrounding space; may be empty.
        admin (bool): Whether confidential documents may match.

    Returns:
        dict[str, Any]: ``documents`` (at most ``cache.SEARCH_LIMIT`` rows),
        ``cut_off`` and ``search_limit`` template values.
    """
    rows: list[aiosqlite.Row] = []
    if query:
        rows = await cache.search_documents(
            query, include_confidential=admin, limit=cache.SEARCH_LIMIT + 1
        )
    return {
        "documents": rows[: cache.SEARCH_LIMIT],
        "cut_off": len(rows) > cache.SEARCH_LIMIT,
        "search_limit": cache.SEARCH_LIMIT,
    }


@router.get(
    "",
    summary="Document folders",
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
)
async def documents_index(
    request: Request,
    q: OptionalSearch = None,
    view: ViewChoice = DEFAULT_VIEW,
) -> Response:
    """Render documents in category or entity folders, with name search.

    Works without JavaScript: the search form submits here with ``q`` and
    ``view``, and the view links are plain links. Authentication: Viewer or
    Admin (ADR-005). Viewers never see confidential documents, in either view.

    Args:
        request (Request): Current request.
        q (OptionalSearch): Optional words to search for.
        view (ViewChoice): ``category`` (default) or ``entity``.

    Returns:
        Response: Rendered documents page.
    """
    admin = include_confidential(request)
    query = (q or "").strip()
    return render(
        request,
        "pages/documents.html",
        section="documents",
        view=view,
        folders=await _folders(view, admin=admin),
        owners=await cache.get_entity_names(),
        query=query,
        **(await _name_matches(query, admin=admin)),
        **(await freshness("documents")),
    )


@router.get(
    "/folders",
    summary="Document folders (HTMX partial)",
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
)
async def documents_folders(
    request: Request,
    view: ViewChoice = DEFAULT_VIEW,
) -> Response:
    """Return the view switch and folders used by the Documents page.

    Authentication: Viewer or Admin (ADR-005). Viewers never see confidential
    documents, in either view.

    Args:
        request (Request): Current request.
        view (ViewChoice): ``category`` (default) or ``entity``.

    Returns:
        Response: HTML fragment with the view links and the folders.
    """
    return render(
        request,
        "partials/document_folders.html",
        section="documents",
        view=view,
        folders=await _folders(view, admin=include_confidential(request)),
        owners=await cache.get_entity_names(),
    )


def _page_address(query: str, view: DocumentView) -> str:
    """Return the Documents page address that shows one search and view.

    Args:
        query (str): Search text without surrounding space; may be empty.
        view (DocumentView): ``category`` or ``entity``.

    Returns:
        str: Relative address; plain when there is nothing to remember.
    """
    if query:
        return f"/documents?{urlencode({'q': query, 'view': view})}"
    if view != DEFAULT_VIEW:
        return f"/documents?{urlencode({'view': view})}"
    return "/documents"


@router.get(
    "/search",
    summary="Search documents by name, category or owner (HTMX partial)",
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
)
async def documents_search(
    request: Request,
    q: LiveSearch = "",
    view: ViewChoice = DEFAULT_VIEW,
) -> Response:
    """Return the search results fragment used by the Documents page.

    An empty search returns an empty fragment, so clearing the box clears the
    old results instead of leaving them on the page.

    When the document service is not connected the fragment says so, as the
    full page does, instead of listing links that could only answer 503.

    The browser keeps no copy of the page, so Back rebuilds it from the
    address. ``HX-Replace-Url`` makes the address match what is on screen
    without adding a step to the history.

    Args:
        request (Request): Current request.
        q (LiveSearch): Words to find in names, categories and owners; may be
            empty.
        view (ViewChoice): Folder view shown under the results.

    Returns:
        Response: HTML fragment listing matching documents.
    """
    query = q.strip()
    response = render(
        request,
        "partials/document_results.html",
        section="documents",
        query=query,
        **(await _name_matches(query, admin=include_confidential(request))),
    )
    response.headers["HX-Replace-Url"] = _page_address(query, view)
    return response


@router.get(
    "/inside",
    summary="Search inside documents",
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
    responses={429: {"description": "Too many searches, or one still running"}},
)
async def documents_inside(request: Request, q: InsideSearch = "") -> Response:
    """Search what family documents say and list the closest ones.

    A plain GET that works without JavaScript and runs only when the form is
    sent, never while typing. Authentication: Viewer or Admin (ADR-005).
    Viewers never see confidential documents. Each person has their own limit
    on searches, apart from their questions.

    Args:
        request (Request): Current request.
        q (InsideSearch): Words or a question; blank shows only the form.

    Returns:
        Response: The page with results, a calm sentence when search failed or
        was too slow, or 429 with ``Retry-After`` when the limit refused it.
    """
    query = q.strip()
    found = None
    if (
        query
        and load_settings().is_connected("llc_manager")
        and document_search_connected()
    ):
        principal = getattr(request.state, "principal", None)
        found = await document_search.search_inside(
            query,
            include_confidential=include_confidential(request),
            user=str(getattr(principal, "username", "") or "unknown"),
            factory=build_search_service,
        )
    refused = found is not None and found.retry_after is not None
    response = render(
        request,
        "pages/document_inside.html",
        section="documents",
        status_code=status.HTTP_429_TOO_MANY_REQUESTS if refused else 200,
        query=query,
        found=found,
        **(await freshness("documents")),
    )
    if found is not None and found.retry_after is not None:
        response.headers["Retry-After"] = str(found.retry_after)
    return response


_FILE_RESPONSES: dict[int | str, dict[str, str]] = {
    200: {"description": "The file, streamed from the document service"},
    404: {"description": "Document not found, or not visible to this user"},
    502: {"description": "The document service failed or refused the request"},
    503: {"description": "The document service is not connected"},
    504: {"description": "The document service did not answer in time"},
}


async def _stream_document(
    request: Request,
    document_id: str,
    requested: document_files.Disposition,
) -> StreamingResponse:
    """Check visibility in the cache, then stream the file from upstream.

    Args:
        request (Request): Current request.
        document_id (str): Document identifier from the path.
        requested (document_files.Disposition): ``inline`` or ``attachment``.

    Returns:
        StreamingResponse: The file with safe headers.

    Raises:
        HTTPException: 404 when unknown or hidden from this user (no upstream
            request is made), 503 when the document service is not
            connected, or the mapped status of an upstream failure.
    """
    # #CRITICAL: security: visibility is decided from the cache before any
    # upstream request, so a Viewer never causes a confidential file to be
    # fetched. #VERIFY: tests/unit/test_document_files.py proves no request.
    # #EDGE: a document marked confidential upstream stays visible to Viewers
    # until the next successful documents refresh (scheduled every 12 hours).
    # A failed refresh keeps the old cache, so the window lasts until one
    # succeeds; a malformed item is skipped rather than failing the refresh.
    # #VERIFY: after marking a document confidential, trigger
    # ``POST /admin/refresh/documents`` and confirm success in
    # ``/admin/refresh-status``.
    document = await cache.get_document(
        document_id, include_confidential=include_confidential(request)
    )
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    settings = load_settings()
    try:
        connection = settings.backend_connection("llc_manager")
    except BackendConfigError:
        logger.warning("document_file_failed", reason="backend_misconfigured")
        connection = None
    if connection is None:
        logger.info("document_file_failed", reason="backend_not_connected")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    try:
        upstream = await document_files.open_upstream(
            connection,
            str(document["id"]),
            timeout_seconds=settings.backend_timeout_seconds,
        )
    except document_files.FileProxyError as exc:
        raise HTTPException(status_code=exc.status_code) from exc
    built = False
    try:
        headers = document_files.response_headers(
            upstream, title=str(document["name"]), requested=requested
        )
        built = True
    finally:
        if not built:
            # Nothing will stream, so nothing else would close the upstream.
            await upstream.aclose()
    return document_files.UpstreamFileResponse(upstream, headers=headers)


@router.get(
    "/{document_id}/preview",
    summary="Inline document preview",
    response_class=StreamingResponse,
    responses=_FILE_RESPONSES,
)
async def document_preview(request: Request, document_id: str) -> StreamingResponse:
    """Show a document in the browser.

    PDFs and images open inline; any other type downloads instead. A link
    may add ``#page=N`` to open a PDF at a page. Authentication: Viewer or
    Admin (ADR-005); Viewers get 404 for confidential documents.

    Args:
        request (Request): Current request.
        document_id (str): Document identifier.

    Returns:
        StreamingResponse: The file, shown inline when its type allows.
    """
    return await _stream_document(request, document_id, "inline")


@router.get(
    "/{document_id}/download",
    summary="Download a document",
    response_class=StreamingResponse,
    responses=_FILE_RESPONSES,
)
async def document_download(request: Request, document_id: str) -> StreamingResponse:
    """Download a document as a file.

    Authentication: Viewer or Admin (ADR-005); Viewers get 404 for
    confidential documents.

    Args:
        request (Request): Current request.
        document_id (str): Document identifier.

    Returns:
        StreamingResponse: The file as an attachment.
    """
    return await _stream_document(request, document_id, "attachment")
