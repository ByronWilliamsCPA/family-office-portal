# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Tests for the wave-2 hardening items (security review L1 to L4)."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from app.config import local_today
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.models import BalanceRow

if TYPE_CHECKING:
    from httpx import AsyncClient

pytestmark = pytest.mark.usefixtures("portal_env")

ENTITY = "11111111-2222-4333-8444-555555555555"
UNSAFE = {"GET", "HEAD", "OPTIONS"}


def _row(**overrides: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return a valid delivery row, with overrides."""
    return {
        "account_id": "pp:example-1",
        "account_name": "Example Brokerage",
        "entity_id": ENTITY,
        "category": "Investments",
        "source": "broker_report",
        "value": "1.00",
        "currency": "USD",
        "as_of": local_today().isoformat(),
        **overrides,
    }


# --- L1: future dates ------------------------------------------------------


def test_as_of_today_and_tomorrow_are_accepted() -> None:
    """Tomorrow is allowed so a collector in an earlier zone is not refused."""
    BalanceRow(**_row())
    BalanceRow(**_row(as_of=(local_today() + timedelta(days=1)).isoformat()))


@pytest.mark.parametrize("days", [2, 30, 3000])
def test_as_of_beyond_tomorrow_is_refused(days: int) -> None:
    """A date well in the future cannot become the latest balance."""
    with pytest.raises(ValidationError):
        BalanceRow(**_row(as_of=(local_today() + timedelta(days=days)).isoformat()))


def test_reconciled_through_in_the_future_is_refused() -> None:
    """The bank reconciliation date may not be later than tomorrow either."""
    future = (local_today() + timedelta(days=5)).isoformat()
    with pytest.raises(ValidationError):
        BalanceRow(
            **_row(
                account_id="xero:b",
                source="xero_bank",
                category="Cash",
                as_of=future,
                reconciled_through=future,
            )
        )


def test_an_explicit_null_reconciled_through_is_accepted() -> None:
    """A collector may send ``null`` for the optional date."""
    assert BalanceRow(**_row(reconciled_through=None)).reconciled_through is None


def test_future_date_error_does_not_echo_the_value() -> None:
    """The error names the problem, not the submitted date."""
    future = (local_today() + timedelta(days=400)).isoformat()
    with pytest.raises(ValidationError) as caught:
        BalanceRow(**_row(as_of=future))
    assert future not in caught.value.errors()[0]["msg"]


# --- L2: cross-origin check on every browser-reachable write ---------------


async def test_admin_refresh_refuses_cross_site_post(client: AsyncClient) -> None:
    """A cross-site post to the admin refresh gets 403."""
    async with client as ac:
        response = await ac.post(
            "/admin/refresh/entities",
            json={},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
    assert response.status_code == 403


async def test_admin_refresh_refuses_foreign_origin_without_fetch_metadata(
    client: AsyncClient,
) -> None:
    """With no Fetch Metadata, an Origin for another host gets 403."""
    async with client as ac:
        response = await ac.post(
            "/admin/refresh/entities",
            json={},
            headers={"Origin": "https://evil.example"},
        )
    assert response.status_code == 403


@pytest.mark.parametrize("site", ["same-origin", "none"])
async def test_admin_refresh_allows_same_origin(client: AsyncClient, site: str) -> None:
    """Same-origin posts still work."""
    async with client as ac:
        response = await ac.post(
            "/admin/refresh/entities", json={}, headers={"Sec-Fetch-Site": site}
        )
    assert response.status_code == 202


async def test_admin_refresh_allows_a_client_with_no_browser_headers(
    client: AsyncClient,
) -> None:
    """Scripts and tests that send neither header are not refused."""
    async with client as ac:
        response = await ac.post("/admin/refresh/entities", json={})
    assert response.status_code == 202


async def test_every_write_route_refuses_cross_site_posts(
    client: AsyncClient,
) -> None:
    """New write routes are covered by default.

    Only the machine intake is exempt: it has no browser caller and checks its
    own key. Any other non-read route must answer 403 to a cross-site post.
    """
    from app.main import app  # noqa: PLC0415

    exempt = {"/api/v1/balances"}
    checked: list[str] = []
    async with client as ac:
        for route_path, operations in app.openapi()["paths"].items():
            if route_path in exempt:
                continue
            for method in {m.upper() for m in operations} - UNSAFE:
                response = await ac.request(
                    method,
                    route_path.replace("{service}", "entities"),
                    json={},
                    headers={"Sec-Fetch-Site": "cross-site"},
                )
                assert response.status_code == 403, (method, route_path)
                checked.append(f"{method} {route_path}")
    assert any("/admin/refresh" in item for item in checked)
    assert any("/chat/ask" in item for item in checked)


# --- L3: log lines carry no raw control characters -------------------------


async def test_denied_path_is_logged_without_control_characters(
    anon_client: AsyncClient,
) -> None:
    """An ESC byte in the path cannot reach the log line."""
    async with anon_client as ac:
        with capture_logs() as logs:
            await ac.get("/documents%1b%5b2Jx%0d%0aforged")
    denied = [entry for entry in logs if entry["event"] == "auth_denied"]
    assert denied
    for entry in denied:
        path = str(entry["path"])
        assert all(ch.isprintable() for ch in path)
        assert "documents" in path


async def test_long_denied_path_is_cut_short(anon_client: AsyncClient) -> None:
    """A very long path does not fill the log."""
    async with anon_client as ac:
        with capture_logs() as logs:
            await ac.get("/documents/" + "a" * 5000)
    denied = [entry for entry in logs if entry["event"] == "auth_denied"]
    assert denied
    assert len(str(denied[0]["path"])) <= 200


# --- L4: security headers, no interactive API docs -------------------------


async def test_html_pages_carry_security_headers(client: AsyncClient) -> None:
    """Pages cannot be framed or sniffed, and send a minimal referrer."""
    async with client as ac:
        response = await ac.get("/")
    assert response.status_code == 200
    headers = response.headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "same-origin"
    policy = headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    assert "object-src 'none'" in policy
    assert "base-uri 'self'" in policy
    # Only the portal's own script files; htmx hx-on attributes need eval.
    assert "script-src 'self' 'unsafe-eval';" in policy


async def test_error_pages_carry_security_headers(client: AsyncClient) -> None:
    """404 pages are covered too."""
    async with client as ac:
        response = await ac.get("/no-such-page")
    assert response.status_code == 404
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_headers_set_by_a_route_are_kept() -> None:
    """The document stream keeps its own framing rule (it is shown in a frame)."""
    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        """Send a response that already sets one security header."""
        del scope, receive
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-frame-options", b"SAMEORIGIN")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    async def collect(message: dict[str, Any]) -> None:
        """Record each message sent."""
        sent.append(message)

    async def receive() -> dict[str, Any]:
        """Return an empty request message."""
        return {"type": "http.request"}

    app = SecurityHeadersMiddleware(inner)
    await app({"type": "http", "path": "/x", "headers": []}, receive, collect)
    values = [v for k, v in sent[0]["headers"] if k == b"x-frame-options"]
    assert values == [b"SAMEORIGIN"]


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_interactive_api_docs_are_off(client: AsyncClient, path: str) -> None:
    """The portal publishes no API explorer or schema route."""
    async with client as ac:
        response = await ac.get(path)
    assert response.status_code == 404


def test_future_check_falls_back_to_utc_when_settings_do_not_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model built without settings still refuses a far-future date."""
    from app import models  # noqa: PLC0415

    def _unset() -> None:
        """Fail the way unset settings do."""
        msg = "settings unset"
        raise ValueError(msg)

    monkeypatch.setattr(models, "local_today", _unset)
    BalanceRow(**_row())
    with pytest.raises(ValidationError):
        BalanceRow(**_row(as_of="2999-01-01"))


async def test_non_http_scopes_pass_through_untouched() -> None:
    """The lifespan scope reaches the app without wrapping."""
    seen: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        """Record the scope type."""
        del receive, send
        seen.append(scope["type"])

    async def receive() -> dict[str, Any]:
        """Return an empty request message."""
        return {}

    async def send(message: dict[str, Any]) -> None:
        """Discard the message."""
        del message

    await SecurityHeadersMiddleware(inner)({"type": "lifespan"}, receive, send)
    assert seen == ["lifespan"]
