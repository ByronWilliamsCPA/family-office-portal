# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Response headers for every portal answer.

Pages may not be framed or sniffed, and the browser may keep nothing outside
``/static/``: the tablet is shared, and a kept page would show balances and
document names on Back after sign-out. Static files hold nothing private, so the
browser may keep them but must ask each time whether they changed; otherwise it
could show a new page with last month's styles or script. A header a route
already set is left alone: the document stream sets its own framing rule because
the page shows it in a frame.

Only script files the portal serves may run. ``'unsafe-eval'`` stays because
htmx evaluates ``hx-on`` attributes, so script tags and ``on...`` attributes
slipped into a page are refused, but htmx attributes would still be obeyed:
escaping what the pages show remains the main defence.

``form-action`` also names the sign-in address. Once a session has expired the
proxy answers a form post with a redirect there, and the browser follows it
only if the address is listed.

#ASSUME: security: the tablet's browser honours ``no-store`` when Back is
pressed, its back-forward cache included.
#VERIFY: on the tablet, sign out and press Back; no family figure or name may
appear.

#ASSUME: security: the sign-in page is on the same scheme, host and port as
``AUTHENTIK_ISSUER``.
#VERIFY: on the deployment, let a session expire and press Enter in the
document search; the sign-in page must appear.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import structlog

from app.middleware.authentik import STATIC_PATH_PREFIX, routed_path
from app.url_check import is_http_url

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = structlog.get_logger(__name__)

# ``form-action`` is last so the sign-in address can be appended to it.
_CSP = (
    b"frame-ancestors 'none'; object-src 'none'; base-uri 'self'; "
    b"script-src 'self' 'unsafe-eval'; form-action 'self'"
)
_CSP_NAME = b"content-security-policy"
_CACHE_CONTROL = b"cache-control"
# A DNS name or an IPv4 address. Anything else (a wildcard, a quote, a space, a
# semicolon) could widen or break the policy if copied into it.
_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*")

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (_CSP_NAME, _CSP),
    (_CACHE_CONTROL, b"private, no-store"),
)


def sign_in_origin(issuer: str) -> str | None:
    """Return the scheme, host and port of the sign-in address.

    Args:
        issuer (str): ``AUTHENTIK_ISSUER``.

    Returns:
        str | None: For example ``https://auth.example.com``, without any path
        or user name; None, with one warning, when the value is not an http or
        https address with a plain host name.
    """
    if is_http_url(issuer):
        parts = urlsplit(issuer.strip())
        host = parts.hostname or ""
        if _HOST.fullmatch(host):
            port = "" if parts.port is None else f":{parts.port}"
            return f"{parts.scheme}://{host}{port}"
    logger.warning(
        "sign_in_origin_unusable",
        variable="AUTHENTIK_ISSUER",
        detail="an expired session cannot redirect a form post to sign in",
    )
    return None


class SecurityHeadersMiddleware:
    """Add the headers in ``SECURITY_HEADERS`` unless the route set them.

    Files under ``/static/`` get ``Cache-Control: no-cache`` in place of the
    page rule, so they are kept and revalidated by their ``ETag``.

    Args:
        app (ASGIApp): The next ASGI application.
        sign_in (str | None): Origin from ``sign_in_origin`` that form posts
            may also be redirected to.
    """

    def __init__(self, app: ASGIApp, *, sign_in: str | None = None) -> None:
        self.app = app
        headers = dict(SECURITY_HEADERS)
        if sign_in is not None:
            headers[_CSP_NAME] += b" " + sign_in.encode("ascii")
        self._headers = tuple(headers.items())
        self._static_headers = tuple({**headers, _CACHE_CONTROL: b"no-cache"}.items())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on and add headers to the response start.

        Args:
            scope (Scope): ASGI connection scope.
            receive (Receive): ASGI receive channel.
            send (Send): ASGI send channel.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        added = (
            self._static_headers
            if routed_path(scope).startswith(STATIC_PATH_PREFIX)
            else self._headers
        )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers.extend(
                    (name, value) for name, value in added if name not in present
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
