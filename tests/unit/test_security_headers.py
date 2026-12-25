# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Response headers for a tablet that several people share.

Covers the cache rule: nothing outside ``/static/`` may be kept by the
browser.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import PlainTextResponse

from app.middleware.security_headers import SecurityHeadersMiddleware

if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.types import ASGIApp

NO_STORE = "private, no-store"


async def _get(app: ASGIApp, path: str, **scope: str) -> Any:  # noqa: ANN401
    """Request one path from an ASGI app.

    Args:
        app (ASGIApp): App under test.
        path (str): Request path.
        **scope (str): ``root_path``, when the app is mounted under a prefix.

    Returns:
        Any: The httpx response.
    """
    transport = ASGITransport(app=app, **scope)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        return await ac.get(path)


# --- Nothing outside /static/ is kept by the browser -----------------------


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/", 200),
        ("/finances", 200),
        ("/documents", 200),
        ("/documents/folders", 200),
        ("/documents/search?q=x", 200),
        ("/admin/refresh-status", 200),
        ("/admin/manual-marks", 200),
        ("/no-such-page", 404),
        ("/documents?view=nonsense", 422),
        ("/health", 200),
    ],
)
async def test_pages_fragments_and_errors_are_never_stored(
    client: AsyncClient, admin_headers: dict[str, str], path: str, status: int
) -> None:
    """A page with balances or names must not be there after sign-out."""
    async with client as ac:
        response = await ac.get(path, headers=admin_headers)
    assert response.status_code == status
    assert response.headers["cache-control"] == NO_STORE


async def test_a_refused_page_is_never_stored(anon_client: AsyncClient) -> None:
    """Signing in again must not bring back the stored refusal."""
    async with anon_client as ac:
        response = await ac.get("/finances")
    assert response.status_code == 403
    assert response.headers["cache-control"] == NO_STORE


async def test_a_crashed_page_is_never_stored(
    portal_env: dict[str, str],
    viewer_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 500 page is sent outside the middleware but follows the same rule."""
    assert portal_env

    async def _boom(**_kwargs: object) -> None:
        raise RuntimeError

    monkeypatch.setattr("app.cache.get_documents", _boom)
    app = cast("FastAPI", importlib.import_module("app.main").app)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/documents", headers=viewer_headers)
    assert response.status_code == 500
    assert response.headers["cache-control"] == NO_STORE


async def test_static_files_may_still_be_cached(anon_client: AsyncClient) -> None:
    """Scripts and styles hold nothing private, so they are left alone."""
    async with anon_client as ac:
        response = await ac.get("/static/htmx.min.js")
    assert response.status_code == 200
    assert "cache-control" not in response.headers


async def test_static_files_are_recognised_under_a_mount_prefix() -> None:
    """The rule uses the routed path, as the sign-in check does."""
    app = SecurityHeadersMiddleware(PlainTextResponse("ok"))
    static = await _get(app, "/portal/static/x.js", root_path="/portal")
    page = await _get(app, "/portal/finances", root_path="/portal")
    lookalike = await _get(app, "/portal/staticx", root_path="/portal")
    assert "cache-control" not in static.headers
    assert page.headers["cache-control"] == NO_STORE
    assert lookalike.headers["cache-control"] == NO_STORE


async def test_a_cache_rule_set_by_a_route_is_kept() -> None:
    """A route that chose its own rule is not overridden or doubled."""
    inner = PlainTextResponse("ok", headers={"Cache-Control": "no-cache"})
    response = await _get(SecurityHeadersMiddleware(inner), "/x")
    assert response.headers.get_list("cache-control") == ["no-cache"]
