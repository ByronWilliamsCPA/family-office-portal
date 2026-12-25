# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Response headers for every portal answer.

Pages may not be framed or sniffed, and the browser may keep nothing outside
``/static/``: the tablet is shared, and a kept page would show balances and
document names on Back after sign-out. A header a route already set is left
alone: the document stream sets its own framing rule because the page shows it
in a frame.

#ASSUME: security: the tablet's browser honours ``no-store`` when Back is
pressed, its back-forward cache included.
#VERIFY: on the tablet, sign out and press Back; no family figure or name may
appear.

#ASSUME: security: no ``script-src`` is sent because htmx ``hx-on`` attributes
need ``unsafe-eval``; a strict script policy would break the chat panel.
#VERIFY: if the ``hx-on`` attributes move into ``static/`` scripts, add
``script-src 'self'`` and test the chat panel at 1024x768.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.middleware.authentik import STATIC_PATH_PREFIX, routed_path

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

_CSP = b"frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"
_CACHE_CONTROL = b"cache-control"

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"content-security-policy", _CSP),
    (_CACHE_CONTROL, b"private, no-store"),
)


class SecurityHeadersMiddleware:
    """Add the headers in ``SECURITY_HEADERS`` unless the route set them.

    Files under ``/static/`` get every header but the cache rule: they hold
    nothing private and every page loads them.

    Args:
        app (ASGIApp): The next ASGI application.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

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
        static = routed_path(scope).startswith(STATIC_PATH_PREFIX)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers.extend(
                    (name, value)
                    for name, value in SECURITY_HEADERS
                    if name not in present and not (static and name == _CACHE_CONTROL)
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
