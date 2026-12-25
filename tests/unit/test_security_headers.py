# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Response headers for a tablet that several people share.

Covers the cache rule (nothing outside ``/static/`` may be kept by the
browser), the script rule, and the sign-in address that a form post may be
redirected to once a session has expired.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, cast

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import PlainTextResponse
from structlog.testing import capture_logs

from app.middleware.security_headers import SecurityHeadersMiddleware, sign_in_origin
from tests.conftest import TEST_ISSUER

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import Response
    from starlette.types import ASGIApp

NO_STORE = "private, no-store"


def _directives(policy: str) -> dict[str, list[str]]:
    """Split a content security policy into its directives.

    Args:
        policy (str): Header value.

    Returns:
        dict[str, list[str]]: Sources by directive name.
    """
    parts = [part.split() for part in policy.split(";")]
    return {words[0]: words[1:] for words in parts}


async def _get(app: ASGIApp, path: str, root_path: str = "") -> Response:
    """Request one path from an ASGI app.

    Args:
        app (ASGIApp): App under test.
        path (str): Request path.
        root_path (str): The prefix the app is mounted under, if any.

    Returns:
        Response: The httpx response.
    """
    transport = ASGITransport(app=app, root_path=root_path)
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


async def test_static_files_are_kept_but_checked_each_time(
    anon_client: AsyncClient,
) -> None:
    """A new release must reach the tablet; an unchanged file costs no download."""
    async with anon_client as ac:
        response = await ac.get("/static/htmx.min.js")
        again = await ac.get(
            "/static/htmx.min.js",
            headers={"If-None-Match": response.headers["etag"]},
        )
    assert response.headers["cache-control"] == "no-cache"
    assert again.status_code == 304


async def test_static_files_are_recognised_under_a_mount_prefix() -> None:
    """The rule uses the routed path, as the sign-in check does."""
    app = SecurityHeadersMiddleware(PlainTextResponse("ok"))
    static = await _get(app, "/portal/static/x.js", root_path="/portal")
    page = await _get(app, "/portal/finances", root_path="/portal")
    lookalike = await _get(app, "/portal/staticx", root_path="/portal")
    assert static.headers["cache-control"] == "no-cache"
    assert page.headers["cache-control"] == NO_STORE
    assert lookalike.headers["cache-control"] == NO_STORE


async def test_a_cache_rule_set_by_a_route_is_kept() -> None:
    """A route that chose its own rule is not overridden or doubled."""
    inner = PlainTextResponse("ok", headers={"Cache-Control": "no-cache"})
    response = await _get(SecurityHeadersMiddleware(inner), "/x")
    assert response.headers.get_list("cache-control") == ["no-cache"]


# --- Script policy ---------------------------------------------------------


async def test_only_the_portals_own_script_files_may_run(client: AsyncClient) -> None:
    """Script tags with text in them and script files from elsewhere are refused.

    ``'unsafe-eval'`` stays because htmx evaluates ``hx-on`` attributes.
    """
    async with client as ac:
        response = await ac.get("/")
    policy = _directives(response.headers["content-security-policy"])
    assert policy["script-src"] == ["'self'", "'unsafe-eval'"]


# --- The sign-in address in form-action ------------------------------------


@pytest.mark.parametrize(
    ("issuer", "expected"),
    [
        (TEST_ISSUER, "https://auth.test"),
        ("https://auth.example.com", "https://auth.example.com"),
        ("https://AUTH.Example.com/x?y=1#z", "https://auth.example.com"),
        (
            "https://auth.example.com:9443/application/o/p/",
            "https://auth.example.com:9443",
        ),
        ("http://10.0.0.5:9000/application/o/p/", "http://10.0.0.5:9000"),
        # Joined at run time so secret scanners do not read a credential.
        ("https://someone:" + "hidden@auth.example.com/", "https://auth.example.com"),
    ],
)
def test_sign_in_origin_is_scheme_and_host_only(issuer: str, expected: str) -> None:
    """The path, query and any user name in the issuer are left out."""
    assert sign_in_origin(issuer) == expected


@pytest.mark.parametrize(
    "issuer",
    [
        "authentik",
        "ftp://auth.example.com/",
        "https:///application/o/p/",
        "https://auth.example.com:80a0/",
        "https://*/",
        "https://*.example.com/",
        "https://auth.example.com; script-src */",
        "https://auth.example.com;script-src/",
        "https://auth.example.com,evil.example/",
        "https://auth example.com/",
        "https://'self'/",
        "https://[::1]/",
        "https://auth.example.com\r\nX-Injected: 1/",
    ],
)
def test_an_unusable_issuer_adds_no_origin_and_is_not_quoted(issuer: str) -> None:
    """A value that could widen or break the policy is dropped with a warning."""
    with capture_logs() as logs:
        assert sign_in_origin(issuer) is None
    assert [entry["log_level"] for entry in logs] == ["warning"]
    assert logs[0]["variable"] == "AUTHENTIK_ISSUER"
    assert issuer not in str(logs)


async def test_forms_may_be_redirected_to_the_sign_in_page(client: AsyncClient) -> None:
    """The search form can reach the sign-in page once the session has expired."""
    async with client as ac:
        response = await ac.get("/documents")
    policy = _directives(response.headers["content-security-policy"])
    assert policy["form-action"] == ["'self'", "https://auth.test"]


async def test_without_a_sign_in_origin_forms_stay_on_the_portal() -> None:
    """No origin means the strict rule, never an open one."""
    response = await _get(SecurityHeadersMiddleware(PlainTextResponse("ok")), "/x")
    policy = _directives(response.headers["content-security-policy"])
    assert policy["form-action"] == ["'self'"]
