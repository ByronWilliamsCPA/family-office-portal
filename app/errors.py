# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Plain-English error answers for people, JSON for admin and API callers.

Three handlers cover every way a page can fail: an HTTP error raised by a
route, a request whose parameters do not validate (an old or mistyped link),
and an unexpected exception. A person always gets a portal page with the
navigation and one sentence saying what to do, never a stack trace, a raw
validation message, or a bare line of text.

HTMX swaps nothing on an error status, so its requests get one short line of
text instead of a whole page.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, PlainTextResponse

from app.middleware.security_headers import SECURITY_HEADERS
from app.templating import render

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import FastAPI
    from starlette.requests import Request
    from starlette.responses import Response

logger = structlog.get_logger(__name__)

_NOT_FOUND = 404
_INVALID = 422
_SERVER_ERROR = 500
_DOCUMENT_UNAVAILABLE = frozenset({502, 503, 504})

UNAVAILABLE = "This is not available right now. Please try again later."

_HEADING = "This is not available right now"
_MESSAGE = "Please try again in a few minutes."
_LINK_HEADING = "That link did not work"
_LINK_MESSAGE = "It may be old or mistyped. Please choose a section above."
_DOCUMENT_HEADING = "This document cannot be opened right now"
_DOCUMENT_MESSAGE = "The document is still on file. Please try again in a few minutes."


def _wants_json(request: Request) -> bool:
    return request.url.path.startswith(("/admin", "/health", "/api/"))


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _section(request: Request) -> str:
    """Return the navigation key of the section a failed address belongs to.

    Args:
        request (Request): Current request.

    Returns:
        str: The first path segment; a value that is not a section simply
        highlights nothing.
    """
    return request.url.path.strip("/").split("/", 1)[0]


def _wording(request: Request, status_code: int) -> dict[str, str]:
    if status_code == _INVALID:
        return {"heading": _LINK_HEADING, "message": _LINK_MESSAGE}
    if status_code in _DOCUMENT_UNAVAILABLE and _section(request) == "documents":
        return {
            "heading": _DOCUMENT_HEADING,
            "message": _DOCUMENT_MESSAGE,
            "back_href": "/documents",
            "back_label": "Back to documents",
        }
    return {"heading": _HEADING, "message": _MESSAGE}


def error_response(
    request: Request,
    status_code: int,
    *,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Build the answer a person sees when a page fails.

    Args:
        request (Request): Current request.
        status_code (int): HTTP status to answer with.
        headers (Mapping[str, str] | None): Headers the raised error carried,
            such as ``Allow``.

    Returns:
        Response: A portal page, or one line of text for an HTMX request or
        when the page itself cannot be rendered.
    """
    extra = dict(headers or {})
    if _is_htmx(request):
        return PlainTextResponse(UNAVAILABLE, status_code=status_code, headers=extra)
    try:
        if status_code == _NOT_FOUND:
            page = render(
                request, "pages/not_found.html", section="", status_code=status_code
            )
        else:
            page = render(
                request,
                "pages/error.html",
                section=_section(request),
                status_code=status_code,
                **_wording(request, status_code),
            )
    except Exception as exc:  # noqa: BLE001  # the last resort must not fail too
        logger.error("error_page_failed", error=type(exc).__name__)  # noqa: TRY400  # no traceback: it could quote page values
        return PlainTextResponse(UNAVAILABLE, status_code=status_code, headers=extra)
    page.headers.update(extra)
    return page


async def http_error_page(request: Request, exc: StarletteHTTPException) -> Response:
    """Answer an HTTP error raised by a route or the router.

    Args:
        request (Request): Current request.
        exc (StarletteHTTPException): The raised HTTP error.

    Returns:
        Response: HTML for page routes, JSON for ``/admin``, ``/health`` and
        ``/api/``.
    """
    if _wants_json(request):
        return JSONResponse(
            {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
        )
    return error_response(request, exc.status_code, headers=exc.headers)


async def invalid_request_page(
    request: Request, exc: RequestValidationError
) -> Response:
    """Answer a request whose parameters do not validate.

    Args:
        request (Request): Current request.
        exc (RequestValidationError): What failed; shown only to JSON callers.

    Returns:
        Response: HTML for page routes, FastAPI's JSON for the rest.
    """
    if _wants_json(request):
        return await request_validation_exception_handler(request, exc)
    return error_response(request, _INVALID)


async def server_error_page(request: Request, _exc: Exception) -> Response:
    """Answer an unexpected exception.

    Starlette runs this outside every middleware, so the security headers are
    added here, and it raises the exception again afterwards so the server
    logs it as before.

    Args:
        request (Request): Current request.
        _exc (Exception): The exception; never shown.

    Returns:
        Response: HTML for page routes, JSON for ``/admin``, ``/health`` and
        ``/api/``.
    """
    response: Response
    if _wants_json(request):
        response = JSONResponse(
            {"detail": "Internal Server Error"}, status_code=_SERVER_ERROR
        )
    else:
        response = error_response(request, _SERVER_ERROR)
    for name, value in SECURITY_HEADERS:
        response.headers.setdefault(name.decode("ascii"), value.decode("ascii"))
    return response


def install_error_handlers(app: FastAPI) -> None:
    """Register the three handlers on the application.

    Args:
        app (FastAPI): The application instance.
    """
    app.exception_handler(StarletteHTTPException)(http_error_page)
    app.exception_handler(RequestValidationError)(invalid_request_page)
    app.exception_handler(Exception)(server_error_page)
