# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Cross-site request check for routes a browser can post to.

The portal has no CSRF token. A browser marks a cross-site post with
``Sec-Fetch-Site: cross-site`` or ``same-site``; only ``same-origin`` and
``none`` pass. When that header is absent (an old browser or a non-browser
client) an ``Origin`` header, if present, must match the request's own host.

#EDGE: security: a client that sends neither header is let through; it is not
a browser acting for a signed-in person. #VERIFY that deployed browsers send
Fetch Metadata headers (all current ones do).
#ASSUME: security: the sign-in cookie is ``SameSite=Lax`` or stricter, so a
cross-site form post does not carry it. #VERIFY the cookie attribute at the
auth proxy before relying on it.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import HTTPException, Request, status

# ``same-site`` is refused: a sibling subdomain is not this page.
SAME_ORIGIN = frozenset({"same-origin", "none"})


def is_cross_origin(request: Request) -> bool:
    """Say whether the request looks like it came from another site.

    Args:
        request (Request): Current request.

    Returns:
        bool: True when Fetch Metadata says anything but same-origin or
        none; when that header is absent, True when an ``Origin`` header names
        a different host.
    """
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site not in SAME_ORIGIN
    origin = request.headers.get("origin")
    if origin is None:
        return False
    return urlsplit(origin).netloc != request.headers.get("host", "")


def refuse_cross_origin(request: Request) -> None:
    """Route dependency: answer 403 to a cross-site post.

    Args:
        request (Request): Current request.

    Raises:
        HTTPException: 403 when the request is cross-site.
    """
    if is_cross_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
