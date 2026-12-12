# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""FastAPI application: startup checks, lifespan, middleware, and routes.

Identity comes from the Authentik forward-auth middleware described in
ADR-005. Page route handlers read only from the SQLite cache (ADR-003), except
the document file proxy, which streams preview and download from the document
service (ADR-007); the APScheduler refresh jobs fill the cache. The balance
intake route authenticates with its own key and writes delivered balances
(ADR-003 and ADR-005 amendments of 2026-10-05).
"""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.staticfiles import StaticFiles

from app import __version__
from app.chat.settings import check_chat_settings
from app.config import (
    BackendConfigError,
    check_backends,
    check_balance_intake,
    display_zone,
    load_settings,
)
from app.db import init_schema
from app.middleware import AuthConfigError, AuthentikAuthMiddleware, AuthentikSettings
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.routes import (
    admin,
    balances,
    chat,
    documents,
    entities,
    finances,
    health,
    home,
    portfolio,
)
from app.scheduler import build_scheduler, clear_shutdown, request_shutdown
from app.templating import render

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from starlette.requests import Request
    from starlette.responses import Response

_REQUIRED_ENV_VARS = (
    "AUTHENTIK_JWT_SECRET",
    "AUTHENTIK_ISSUER",
    "AUTHENTIK_AUDIENCE",
    "SQLITE_PATH",
)

for _var in _REQUIRED_ENV_VARS:
    if not os.environ.get(_var):
        sys.stderr.write(f"Missing required environment variable: {_var}\n")
        sys.exit(1)

try:
    _AUTH_SETTINGS = AuthentikSettings.from_env()
except AuthConfigError as _exc:
    sys.stderr.write(f"Invalid authentication configuration: {_exc}\n")
    sys.exit(1)


try:
    _SETTINGS = load_settings()
    check_backends(_SETTINGS)
    check_balance_intake(_SETTINGS, jwt_secret=_AUTH_SETTINGS.jwt_secret)
except BackendConfigError as _exc:
    sys.stderr.write(f"Invalid backend configuration: {_exc}\n")
    sys.exit(1)

# Resolve the display zone once now, so an unusable DISPLAY_TIMEZONE is
# reported at startup (one warning, then UTC) rather than on first use.
display_zone(_SETTINGS)

_CHAT_PROBLEM = check_chat_settings()
if _CHAT_PROBLEM is not None:
    sys.stderr.write(f"Invalid chat configuration: {_CHAT_PROBLEM}\n")
    sys.exit(1)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    """Initialize the schema and run the refresh scheduler for the app's life.

    Args:
        _app (FastAPI): The application instance.

    Yields:
        None: Control while the application serves requests.
    """
    settings = load_settings()
    init_schema(settings.sqlite_path)
    scheduler = build_scheduler(settings) if settings.scheduler_enabled else None
    clear_shutdown()
    if scheduler is not None:
        scheduler.start()  # pyright: ignore[reportUnknownMemberType]  # untyped APScheduler 3
    try:
        yield
    finally:
        # End any scheduled refresh sleeping on a rate limit before the
        # scheduler stops, so that sleep does not hold the process open. Set
        # whether or not a scheduler runs.
        request_shutdown()
        if scheduler is not None:
            scheduler.shutdown(wait=False)  # pyright: ignore[reportUnknownMemberType]


app: FastAPI = FastAPI(
    title="Family Office Portal",
    description=(
        "Private read-only family estate portal aggregating entity, document, "
        "finance, and portfolio data from internal backend services behind a "
        "SQLite read-through cache. Runs behind Authentik forward auth. "
        "Page routes and the admin manual-marks page return server-rendered HTML; "
        "the other admin routes and the health route return JSON. See "
        "docs/planning/tech-spec.md for the full contract."
    ),
    version=__version__,
    contact={"name": "Byron Williams"},
    license_info={"name": "MIT", "identifier": "MIT"},
    lifespan=lifespan,
    # No interactive docs or schema route: the contract is exported to
    # docs/api/openapi.json by scripts/export_openapi.py (app.openapi()).
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    openapi_tags=[
        {"name": "health", "description": "Liveness probes for orchestrators."},
        {
            "name": "balances",
            "description": "Account balance intake for the collector (API key).",
        },
        {"name": "home", "description": "Landing dashboard."},
        {
            "name": "chat",
            "description": "Questions about documents and balances (live model call).",
        },
        {"name": "documents", "description": "Document folders, search, and previews."},
        {"name": "finances", "description": "Account totals and digital currency."},
        {"name": "portfolio", "description": "Holdings from pp-security-master."},
        {"name": "entities", "description": "LLC and trust views from llc-manager."},
        {
            "name": "admin",
            "description": "Refresh status and manual refresh triggers (Admin role).",
        },
    ],
)

app.add_middleware(AuthentikAuthMiddleware, settings=_AUTH_SETTINGS)
# Added last so it is outermost and also covers the 403 pages auth returns.
app.add_middleware(SecurityHeadersMiddleware)


@app.exception_handler(StarletteHTTPException)
async def http_error_page(request: Request, exc: StarletteHTTPException) -> Response:
    """Show plain-English pages to people and JSON to admin and API callers.

    Args:
        request (Request): Current request.
        exc (StarletteHTTPException): The raised HTTP error.

    Returns:
        Response: HTML for page routes, JSON for ``/admin``, ``/health`` and
        ``/api/``.
    """
    path = request.url.path
    if path.startswith(("/admin", "/health", "/api/")):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    if exc.status_code == 404:  # noqa: PLR2004  # HTTP status
        return render(request, "pages/not_found.html", section="", status_code=404)
    return PlainTextResponse(
        "This is not available right now. Please try again later.",
        status_code=exc.status_code,
    )


_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

app.include_router(health.router)
app.include_router(balances.router)
app.include_router(home.router)
app.include_router(chat.router)
app.include_router(documents.router)
app.include_router(finances.router)
app.include_router(portfolio.router)
app.include_router(entities.router)
app.include_router(admin.router)
