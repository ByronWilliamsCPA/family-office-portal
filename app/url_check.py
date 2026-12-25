# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""One check for a configured service URL, shared by the settings modules.

Client libraries raise on a malformed URL with a message that can echo it,
userinfo included, so each settings module runs this check first and reports
only the variable name.
"""

from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx

# ASCII control characters are the codes below the space and DEL.
_SPACE = 0x20
_DELETE = 0x7F
# One part of a host name between dots: letters of any script, digits, "-" and
# "_" (container names use it), no longer than DNS allows.
_LABEL = re.compile(r"[\w-]{1,63}")


def _is_host(host: str) -> bool:
    """Say whether a host is an IPv6 address or a name with well-formed parts.

    Args:
        host (str): The host as ``urlsplit`` reads it, without brackets.

    Returns:
        bool: False for a space or other stray character, an empty or over-long
        part (``a..b``, ``.a``), or a colon outside an IPv6 address.
    """
    if ":" in host:
        try:
            ip_address(host)
        except ValueError:
            return False
        return True
    labels = host.removesuffix(".").split(".")
    return all(_LABEL.fullmatch(label) for label in labels)


def is_http_url(url: str) -> bool:
    """Say whether a URL is http or https with a usable host and port.

    ASCII control characters are rejected before parsing because ``urlsplit``
    silently drops tabs and newlines, so a value such as ``ht<newline>tp://host``
    would otherwise be accepted as ``http://host``.

    Args:
        url (str): The configured URL.

    Returns:
        bool: False if the value contains an ASCII control character, the
        scheme is not http or https, the host is missing or malformed, or the
        port is empty or not a number from 0 to 65535; True otherwise.
    """
    if any(ord(char) < _SPACE or ord(char) == _DELETE for char in url):
        return False
    try:
        parts = urlsplit(url.strip())
        _ = parts.port  # raises ValueError for a port that is not 0-65535
        # The client's own reading of the host, which refuses a broken "xn--"
        # name that looks fine otherwise.
        _ = httpx.URL(url.strip()).host
    except (ValueError, httpx.InvalidURL):
        return False
    return (
        parts.scheme in {"http", "https"}
        # A doubled scheme, "http://http://name", reads as the host "http"
        # followed by an empty port.
        and not parts.netloc.endswith(":")
        and _is_host(parts.hostname or "")
    )
