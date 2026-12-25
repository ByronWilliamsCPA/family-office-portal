# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Every way a page can fail still gives a person a portal page.

Covers HTTP errors, parameters that do not validate, and unexpected
exceptions, for page routes (HTML with the navigation), HTMX requests (one
line of text) and admin and API callers (JSON).
"""

from __future__ import annotations

import importlib
import sqlite3
from typing import TYPE_CHECKING, cast

import pytest
from httpx import ASGITransport, AsyncClient

from app import errors
from app.middleware.security_headers import SECURITY_HEADERS
from app.templating import NAV_ITEMS

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

PRIVATE_TEXT = "balance 987654 for a named person"  # not a credential


@pytest.fixture
def crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every page that reads documents raise an unexpected error."""

    async def _boom(**_kwargs: object) -> None:
        raise RuntimeError(PRIVATE_TEXT)

    monkeypatch.setattr("app.cache.get_documents", _boom)


@pytest.fixture
def server(portal_env: dict[str, str]) -> AsyncClient:
    """Return a client that sees a 500 the way a browser does.

    Starlette sends the page and then raises the exception again for the
    server log; the default test transport would raise it here instead.
    """
    assert portal_env["SQLITE_PATH"]
    app = cast("FastAPI", importlib.import_module("app.main").app)
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def _assert_portal_page(html: str) -> None:
    for _key, label, href in NAV_ITEMS:
        assert f'href="{href}"' in html
        assert label in html
    assert "Go to the home page" in html
    for leak in ("Traceback", "RuntimeError", PRIVATE_TEXT, "detail", "Internal"):
        assert leak not in html


@pytest.mark.usefixtures("crashing")
@pytest.mark.parametrize("path", ["/", "/documents"])
async def test_unexpected_error_shows_a_portal_page(
    server: AsyncClient, viewer_headers: dict[str, str], path: str
) -> None:
    """A bug behind a page shows navigation and a calm sentence, not raw text."""
    async with server as ac:
        response = await ac.get(path, headers=viewer_headers)
    assert response.status_code == 500
    assert response.headers["content-type"].startswith("text/html")
    assert "This is not available right now" in response.text
    _assert_portal_page(response.text)


@pytest.mark.usefixtures("crashing")
async def test_unexpected_error_keeps_the_security_headers(
    server: AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """The 500 page is sent outside the middleware but has the same headers."""
    async with server as ac:
        response = await ac.get("/documents", headers=viewer_headers)
    for name, value in SECURITY_HEADERS:
        assert response.headers[name.decode()] == value.decode()


async def test_unexpected_admin_error_is_json(
    server: AsyncClient,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admin callers get JSON that does not quote the exception."""

    async def _boom(**_kwargs: object) -> None:
        raise RuntimeError(PRIVATE_TEXT)

    monkeypatch.setattr("app.cache.get_refresh_log", _boom)
    async with server as ac:
        response = await ac.get("/admin/refresh-status", headers=admin_headers)
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}


@pytest.mark.usefixtures("crashing")
async def test_htmx_error_is_one_line_of_text(
    server: AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """HTMX swaps nothing on an error, so it is not sent a whole page."""
    async with server as ac:
        response = await ac.get(
            "/documents/folders", headers={**viewer_headers, "HX-Request": "true"}
        )
    assert response.status_code == 500
    assert response.text == errors.UNAVAILABLE


async def test_a_page_that_cannot_render_falls_back_to_text(
    server: AsyncClient,
    viewer_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the error page itself fails, the person still gets the sentence."""

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(PRIVATE_TEXT)

    monkeypatch.setattr(errors, "render", _boom)
    async with server as ac:
        response = await ac.get("/no-such-page", headers=viewer_headers)
    assert response.status_code == 404
    assert response.text == errors.UNAVAILABLE


@pytest.mark.parametrize(
    "path", ["/documents?view=sideways", f"/documents?q={'a' * 201}"]
)
async def test_mistyped_link_shows_a_portal_page(
    client: AsyncClient, viewer_headers: dict[str, str], path: str
) -> None:
    """A parameter that does not validate is a page, not validation JSON."""
    async with client as ac:
        response = await ac.get(path, headers=viewer_headers)
    assert response.status_code == 422
    assert "That link did not work" in response.text
    _assert_portal_page(response.text)


async def test_admin_validation_error_stays_json(
    client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    """Admin callers still get the machine-readable validation answer."""
    async with client as ac:
        response = await ac.post("/admin/refresh/not-a-service", headers=admin_headers)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][0] == "path"


async def test_wrong_method_keeps_the_allow_header(
    client: AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """The headers a raised error carries reach the caller."""
    async with client as ac:
        response = await ac.post("/finances", headers=viewer_headers)
    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    _assert_portal_page(response.text)


async def test_unopenable_document_says_it_is_still_on_file(
    client: AsyncClient,
    viewer_headers: dict[str, str],
    tmp_db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document the service cannot send right now is explained on a page."""
    monkeypatch.delenv("BACKEND_LLC_MANAGER_URL")
    with sqlite3.connect(tmp_db_path) as conn:
        conn.execute(
            "INSERT INTO documents (id, name, category, is_confidential, fetched_at) "
            "VALUES ('doc-1', 'Lease.pdf', 'Leases', 0, '2026-12-01T00:00:00+00:00')"
        )
    async with client as ac:
        response = await ac.get("/documents/doc-1/preview", headers=viewer_headers)
    assert response.status_code == 503
    assert "This document cannot be opened right now" in response.text
    assert "still on file" in response.text
    assert ">Back to documents</a>" in response.text
    _assert_portal_page(response.text)


@pytest.mark.parametrize("bad_date", ["sometime in 2026", "2026-13-45", "??"])
async def test_a_bad_document_date_does_not_take_down_the_page(
    client: AsyncClient,
    viewer_headers: dict[str, str],
    tmp_db_path: Path,
    bad_date: str,
) -> None:
    """One unreadable date from the backend leaves the document listed."""
    with sqlite3.connect(tmp_db_path) as conn:
        conn.execute(
            "INSERT INTO documents (id, name, category, document_date, "
            "is_confidential, fetched_at) VALUES "
            "('doc-1', 'Lease.pdf', 'Leases', ?, 0, '2026-12-01T00:00:00+00:00')",
            (bad_date,),
        )
    async with client as ac:
        response = await ac.get("/documents", headers=viewer_headers)
    assert response.status_code == 200
    assert "Lease.pdf" in response.text
    assert bad_date not in response.text
