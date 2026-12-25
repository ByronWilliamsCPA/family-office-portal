# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""A tablet that several people share, in a real browser at 1024x768.

Covers what stays behind for the next person (browser storage and the Back
button) and that a live search is still there after Back. Opt-in: run with
``pytest -m e2e --no-cov``.
"""

from __future__ import annotations

import contextlib
import re
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import Error, expect

from tests.e2e.conftest import VIEWPORT

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Browser, Page, Route

    from tests.e2e.conftest import ConsolePage, PortalServer

pytestmark = pytest.mark.e2e

CONFIDENTIAL = "Example Confidential Memo.pdf"
POLICY = "Example Insurance Policy.pdf"
TOTAL = "$1,685,000"


def _sign_in(cp: ConsolePage, portal: PortalServer, *, admin: bool | None) -> None:
    """Change who the browser is signed in as; ``None`` signs out."""
    headers = {} if admin is None else {"X-authentik-jwt": portal.token(admin=admin)}
    cp.page.context.set_extra_http_headers(headers)


def _search_box(page: Page) -> object:
    return page.get_by_label("Find a document by name")


def _nav(page: Page, label: str) -> None:
    page.locator('nav[aria-label="Main"]').get_by_role("link", name=label).click()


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


@pytest.fixture(params=[False, True], ids=["http-cache", "back-forward-cache"])
def cached_page(
    request: pytest.FixtureRequest, browser: Browser, portal: PortalServer
) -> Iterator[Page]:
    """A signed-in page in a browser that caches the way a tablet does.

    The shared fixtures route the stylesheet, which turns the HTTP cache off,
    and Playwright turns the back-forward cache off, so neither is used here.
    """
    launched = None
    if request.param:
        launched = browser.browser_type.launch(
            headless=True, ignore_default_args=["--disable-back-forward-cache"]
        )
    context = (launched or browser).new_context(
        viewport=VIEWPORT,
        extra_http_headers={"X-authentik-jwt": portal.token(admin=False)},
    )
    try:
        yield context.new_page()
    finally:
        context.close()
        if launched is not None:
            launched.close()


def test_back_after_sign_out_shows_no_balances(
    cached_page: Page, portal: PortalServer
) -> None:
    """Once signed out, Back asks the portal again and is refused."""
    page = cached_page
    page.goto(f"{portal.base_url}/")
    expect(page.locator("main")).to_contain_text(TOTAL)
    page.context.set_extra_http_headers({})
    page.goto(f"{portal.base_url}/documents")
    page.go_back()
    expect(page).to_have_url(f"{portal.base_url}/")
    expect(page.locator("body")).not_to_contain_text(TOTAL)
    expect(page.locator("body")).not_to_contain_text("Signed in as")


def test_back_to_an_answer_without_javascript_keeps_no_copy(
    browser: Browser, portal: PortalServer
) -> None:
    """The browser offers to send the question again; a second Back is Home.

    With JavaScript off the answer is a page reached by posting the form. No
    copy of it is kept, so this is what Back can do, and it must not trap.
    """
    context = browser.new_context(
        viewport=VIEWPORT,
        java_script_enabled=False,
        extra_http_headers={"X-authentik-jwt": portal.token(admin=False)},
    )
    try:
        page = context.new_page()
        page.goto(f"{portal.base_url}/")
        page.get_by_label("Your question").fill("Made up question?")
        page.get_by_role("button", name="Ask").click()
        expect(page).to_have_url(f"{portal.base_url}/chat/ask#chat-heading")
        page.goto(f"{portal.base_url}/finances")

        with pytest.raises(Error, match="ERR_CACHE_MISS"):
            page.go_back()
        expect(page).to_have_url(re.compile(r"^chrome-error:"))
        page.go_back()
        expect(page).to_have_url(f"{portal.base_url}/")
        expect(page.locator("main")).to_contain_text(TOTAL)
    finally:
        context.close()


# --------------------------------------------------------------------------- #
# A live search survives Back
# --------------------------------------------------------------------------- #


def test_back_returns_to_the_search(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """Leaving the page and pressing Back shows the same words and results."""
    cp = open_page()
    page = cp.page
    page.goto(f"{portal.base_url}/documents")
    _search_box(page).press_sequentially("Policy")
    expect(page).to_have_url(f"{portal.base_url}/documents?q=Policy&view=category")
    _nav(page, "Finances")
    expect(page.locator("h1")).to_have_text("Finances")
    page.go_back()
    expect(_search_box(page)).to_have_value("Policy")
    expect(page.locator("#search-results")).to_contain_text(POLICY)
    assert cp.errors == []


def test_switching_the_view_keeps_the_search_on_back(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """The address follows a view switch made while a search is showing."""
    cp = open_page()
    page = cp.page
    page.goto(f"{portal.base_url}/documents")
    _search_box(page).press_sequentially("Policy")
    expect(page.locator("#search-results")).to_contain_text(POLICY)
    page.get_by_role("link", name="By entity").click()
    expect(page).to_have_url(f"{portal.base_url}/documents?q=Policy&view=entity")
    _nav(page, "Finances")
    expect(page.locator("h1")).to_have_text("Finances")
    page.go_back()
    expect(_search_box(page)).to_have_value("Policy")
    expect(page.locator("#search-results")).to_contain_text(POLICY)
    expect(page.get_by_role("link", name="By entity")).to_have_attribute(
        "aria-current", "page"
    )
    assert cp.errors == []


def test_a_slow_empty_search_does_not_undo_a_view_switch(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """A search still on its way cannot put the address back to the old view."""
    cp = open_page()
    page = cp.page
    held: list[Route] = []

    def hold_the_first_empty_search(route: Route) -> None:
        if not held and "q=&" in route.request.url:
            held.append(route)
        else:
            route.continue_()

    page.goto(f"{portal.base_url}/documents")
    _search_box(page).press_sequentially("Policy")
    expect(page).to_have_url(re.compile(r"q=Policy"))
    page.route("**/documents/search?**", hold_the_first_empty_search)
    with page.expect_request(re.compile(r"/documents/search\?q=&")):
        _search_box(page).fill("")
    page.get_by_role("link", name="By entity").click()
    expect(page).to_have_url(f"{portal.base_url}/documents?view=entity")
    page.wait_for_timeout(300)
    # The page may have dropped the held request by now; a late answer is the
    # case under test either way.
    with contextlib.suppress(Error):
        held[0].continue_()
    page.wait_for_timeout(500)
    assert page.url == f"{portal.base_url}/documents?view=entity"


@pytest.mark.parametrize("start", ["/documents", "/documents?view=entity"])
def test_clearing_the_box_restores_the_plain_address(
    open_page: Callable[..., ConsolePage], portal: PortalServer, start: str
) -> None:
    """An emptied search box leaves the address it started from."""
    cp = open_page()
    page = cp.page
    page.goto(f"{portal.base_url}{start}")
    _search_box(page).press_sequentially("Policy")
    expect(page).to_have_url(re.compile(r"q=Policy"))
    _search_box(page).fill("")
    expect(page).to_have_url(f"{portal.base_url}{start}")
