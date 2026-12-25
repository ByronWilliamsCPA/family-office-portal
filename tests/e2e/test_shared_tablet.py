# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""A tablet that several people share, in a real browser at 1024x768.

Covers what stays behind for the next person (browser storage, the Back
button), what an expired sign-in shows, which scripts may run, and the page a
refused request gets. Opt-in: run with ``pytest -m e2e --no-cov``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Page

    from tests.e2e.conftest import ConsolePage, PortalServer

pytestmark = pytest.mark.e2e

CONFIDENTIAL = "Example Confidential Memo.pdf"
POLICY = "Example Insurance Policy.pdf"


def _sign_in(cp: ConsolePage, portal: PortalServer, *, admin: bool | None) -> None:
    """Change who the browser is signed in as; ``None`` signs out."""
    headers = {} if admin is None else {"X-authentik-jwt": portal.token(admin=admin)}
    cp.page.context.set_extra_http_headers(headers)


def _search_box(page: Page) -> object:
    return page.get_by_label("Find a document by name")


# --------------------------------------------------------------------------- #
# Nothing is left for the next person
# --------------------------------------------------------------------------- #


def test_back_never_shows_an_admins_page_to_a_viewer(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """A Viewer on the same tab presses Back and gets their own page."""
    cp = open_page(admin=True)
    page = cp.page
    page.goto(f"{portal.base_url}/documents")
    expect(page.locator("main")).to_contain_text(CONFIDENTIAL)
    page.get_by_role("link", name="By entity").click()
    expect(page).to_have_url(re.compile(r"view=entity$"))
    expect(page.locator("#folders")).to_contain_text("Example Trust Agreement.pdf")

    _sign_in(cp, portal, admin=False)
    page.go_back()

    expect(page).to_have_url(f"{portal.base_url}/documents")
    expect(page.locator("header")).to_contain_text("Signed in as Viewer")
    expect(page.locator("main")).to_contain_text("Example Operating Agreement.pdf")
    expect(page.locator("body")).not_to_contain_text(CONFIDENTIAL)


def test_no_copy_of_a_page_is_kept_in_browser_storage(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """Switching views and searching leave no page text on the tablet."""
    cp = open_page(admin=True)
    page = cp.page
    page.goto(f"{portal.base_url}/documents")
    page.get_by_role("link", name="By entity").click()
    expect(page).to_have_url(re.compile(r"view=entity$"))
    _search_box(page).press_sequentially("Policy")
    expect(page.locator("#search-results")).to_contain_text(POLICY)
    page.get_by_role("link", name="By category").click()
    expect(page).to_have_url(re.compile(r"view=category"))
    stored = page.evaluate(
        "Object.keys(localStorage).concat(Object.keys(sessionStorage))"
    )
    assert stored == []
