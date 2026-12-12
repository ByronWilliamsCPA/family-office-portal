# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Response headers that keep portal pages from being framed or sniffed.

A header a route already set is left alone: the document stream sets its own
framing rule because the page shows it in a frame.

#ASSUME: security: no ``script-src`` is sent because htmx ``hx-on`` attributes
need ``unsafe-eval``; a strict script policy would break the chat panel.
#VERIFY: if the ``hx-on`` attributes move into ``static/`` scripts, add
``script-src 'self'`` and test the chat panel at 1024x768.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

_CSP = b"frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"content-security-policy", _CSP),
)


class SecurityHeadersMiddleware:
    """Add the headers in ``SECURITY_HEADERS`` unless the route set them.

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

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers.extend(
                    (name, value)
                    for name, value in SECURITY_HEADERS
                    if name not in present
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
