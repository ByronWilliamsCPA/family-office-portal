# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""One check for a configured service URL, shared by the settings modules.

Client libraries raise on a malformed URL with a message that can echo it,
userinfo included, so each settings module runs this check first and reports
only the variable name.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx

# ASCII control characters are the codes below the space and DEL.
_SPACE = 0x20
_DELETE = 0x7F
# One part of a host name between dots, in ASCII form: letters, digits, "-" and
# "_" (container names use it), no longer than DNS allows.
_LABEL = re.compile(r"[\w-]{1,63}")


def _is_host(host: str) -> bool:
    """Say whether a host the client accepted is one it can also reach out to.

    Args:
        host (str): The host in the ASCII form the client sends, without
            brackets.

    Returns:
        bool: False for a space or other stray character, or an empty or
        over-long part of a name (``a..b``, ``.a``).
    """
    # Only an IPv6 address holds a colon, and the client has already refused a
    # malformed one.
    if ":" in host:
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
        client_url = httpx.URL(url.strip())
        # Decoding the host is what refuses a broken "xn--" name that looks
        # fine otherwise.
        _ = client_url.host
        # The ASCII form is what gets checked below, because a name in another
        # script can hold marks that are not letters.
        sent_host = client_url.raw_host.decode("ascii")
    except (ValueError, httpx.InvalidURL):
        return False
    return (
        parts.scheme in {"http", "https"}
        # A doubled scheme, "http://http://name", reads as the host "http"
        # followed by an empty port.
        and not parts.netloc.endswith(":")
        and _is_host(sent_host)
    )
