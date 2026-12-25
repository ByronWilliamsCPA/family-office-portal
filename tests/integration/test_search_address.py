# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""A live document search keeps the page address in step with the box.

Pages are not stored by the browser, so Back rebuilds them from the address.
The address is replaced, never added to the history, so one Back still leaves
the Documents page.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx import AsyncClient


@pytest.mark.parametrize(
    ("params", "address"),
    [
        ({"q": "trust"}, "/documents?q=trust&view=category"),
        ({"q": "trust", "view": "entity"}, "/documents?q=trust&view=entity"),
        ({"q": "  trust  "}, "/documents?q=trust&view=category"),
        ({"q": "a&view=entity#x"}, "/documents?q=a%26view%3Dentity%23x&view=category"),
        (
            {"q": "caf\u00e9 \r\nX: 1"},
            "/documents?q=caf%C3%A9+%0D%0AX%3A+1&view=category",
        ),
        ({}, "/documents"),
        ({"q": ""}, "/documents"),
        ({"q": "   "}, "/documents"),
        ({"q": "", "view": "entity"}, "/documents?view=entity"),
    ],
)
async def test_live_search_replaces_the_page_address(
    client: AsyncClient,
    viewer_headers: dict[str, str],
    params: dict[str, str],
    address: str,
) -> None:
    """The new address opens the same search in the same view."""
    async with client as ac:
        response = await ac.get(
            "/documents/search", params=params, headers=viewer_headers
        )
        assert response.status_code == 200
        assert response.headers["hx-replace-url"] == address
        assert "hx-push-url" not in response.headers
        page = await ac.get(address, headers=viewer_headers)
    assert page.status_code == 200


async def test_live_search_refuses_an_unknown_view(
    client: AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """The view is one of two words, so nothing else reaches the address."""
    async with client as ac:
        response = await ac.get(
            "/documents/search?q=x&view=other", headers=viewer_headers
        )
    assert response.status_code == 422
