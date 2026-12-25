# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""An expired sign-in, the scripts that may run, and the refused page.

Real browser at 1024x768. Opt-in: run with ``pytest -m e2e --no-cov``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect

from tests.e2e.conftest import SCREENSHOT_DIR

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Page, Route

    from tests.e2e.conftest import ConsolePage, PortalServer

pytestmark = pytest.mark.e2e

POLICY = "Example Insurance Policy.pdf"
# On the sign-in host named by the test issuer, which form posts may reach.
SIGN_IN_PAGE = "https://auth.test/if/flow/sign-in"
MIN_TARGET_PX = 44


def _sign_in(cp: ConsolePage, portal: PortalServer, *, admin: bool | None) -> None:
    """Change who the browser is signed in as; ``None`` signs out."""
    headers = {} if admin is None else {"X-authentik-jwt": portal.token(admin=admin)}
    cp.page.context.set_extra_http_headers(headers)


def _search_box(page: Page) -> object:
    return page.get_by_label("Find a document by name")


# --------------------------------------------------------------------------- #
# An expired sign-in
# --------------------------------------------------------------------------- #


def _to_sign_in(route: Route) -> None:
    route.fulfill(status=302, headers={"location": SIGN_IN_PAGE})


@pytest.mark.parametrize("javascript", [True, False], ids=["js", "no-js"])
def test_enter_after_the_sign_in_expired_reaches_the_sign_in_page(
    open_page: Callable[..., ConsolePage],
    portal: PortalServer,
    javascript: bool,  # noqa: FBT001
) -> None:
    """The search form may follow the redirect to the sign-in host."""
    cp = open_page(javascript=javascript)
    page = cp.page
    page.goto(f"{portal.base_url}/documents")
    page.route(re.compile(r"/documents(/search)?\?"), _to_sign_in)
    _search_box(page).fill("Policy")
    with page.expect_request(
        lambda r: r.url == SIGN_IN_PAGE and r.is_navigation_request(), timeout=5000
    ):
        _search_box(page).press("Enter")
    assert [e for e in cp.errors if "Content Security Policy" in e] == []


# --------------------------------------------------------------------------- #
# Only the portal's own scripts run
# --------------------------------------------------------------------------- #

_RECORD_VIOLATIONS = """
window.__violations = [];
document.addEventListener('securitypolicyviolation', (event) => {
  window.__violations.push(event.violatedDirective + ' ' + event.blockedURI);
});
"""

_INJECT = """
() => {
  const script = document.createElement('script');
  script.textContent = 'window.__script_ran = true';
  document.body.appendChild(script);
  const image = document.createElement('img');
  image.setAttribute('onerror', 'window.__handler_ran = true');
  image.id = 'injected';
  image.alt = '';
  image.src = '/static/no-such-picture.png';
  document.body.appendChild(image);
}
"""


def test_an_injected_script_does_not_run(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """Script text added to a page, as a tag or an attribute, is refused."""
    cp = open_page()
    page = cp.page
    page.add_init_script(_RECORD_VIOLATIONS)
    page.goto(f"{portal.base_url}/documents")
    page.evaluate(_INJECT)
    page.wait_for_function("document.getElementById('injected').complete")
    page.wait_for_function("window.__violations.length >= 2")
    ran = page.evaluate("[!!window.__script_ran, !!window.__handler_ran]")
    assert ran == [False, False]


def _violations(page: Page) -> list[str]:
    return page.evaluate("window.__violations")


def test_every_script_the_pages_use_is_allowed(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """The chart, the question panel and the documents page all still work."""
    cp = open_page()
    page = cp.page
    page.add_init_script(_RECORD_VIOLATIONS)

    page.goto(f"{portal.base_url}/")
    canvas = page.locator("[data-trend-chart] canvas")
    expect(canvas).to_be_visible()
    box = canvas.bounding_box()
    assert box is not None
    assert box["height"] > 0

    # The question panel's inline handlers: clear the box when answered, show
    # a "too many questions" reply, and show a sentence when the request fails.
    question = page.get_by_label("Your question")
    ask = page.get_by_role("button", name="Ask")
    page.route(
        "**/chat/ask",
        lambda route: route.fulfill(
            body="<p>Example answer</p>", headers={"HX-Trigger": "chat-answered"}
        ),
    )
    question.fill("Example question")
    ask.click()
    expect(page.locator("#chat-turns")).to_contain_text("Example answer")
    expect(question).to_have_value("")
    page.unroute("**/chat/ask")
    page.route(
        "**/chat/ask",
        lambda route: route.fulfill(status=429, body="<p>Please wait</p>"),
    )
    question.fill("Another question")
    ask.click()
    expect(page.locator("#chat-turns")).to_contain_text("Please wait")
    page.unroute("**/chat/ask")
    page.route("**/chat/ask", lambda route: route.fulfill(status=500, body=""))
    ask.click()
    expect(page.locator("#chat-problem")).to_be_visible()
    assert _violations(page) == []

    page.goto(f"{portal.base_url}/documents")
    _search_box(page).press_sequentially("Policy")
    expect(page.locator("#search-results")).to_contain_text(POLICY)
    page.get_by_role("link", name="By entity").click()
    expect(page.locator("#folders")).to_contain_text("Example Trust Agreement.pdf")
    page.route("**/documents/search**", lambda route: route.abort())
    _search_box(page).fill("Trust")
    expect(page.locator("#documents-problem")).to_be_visible()
    assert _violations(page) == []

    for path in ("/finances", "/portfolio", "/entities", "/entities/ent-alpha"):
        page.goto(f"{portal.base_url}{path}", wait_until="load")
        assert _violations(page) == [], path


# --------------------------------------------------------------------------- #
# The refused page
# --------------------------------------------------------------------------- #


def test_a_refused_request_shows_a_readable_page(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """Signed out, the page says what may help and links to the home page."""
    cp = open_page()
    page = cp.page
    _sign_in(cp, portal, admin=None)
    response = page.goto(f"{portal.base_url}/documents")
    assert response is not None
    assert response.status == 403
    expect(page.locator("h1")).to_be_visible()
    expect(page.locator("main")).to_contain_text("sign in")
    link = page.get_by_role("link", name="Go to the home page")
    expect(link).to_have_attribute("href", "/")
    box = link.bounding_box()
    assert box is not None
    assert min(box["width"], box["height"]) >= MIN_TARGET_PX, box
    assert page.evaluate("document.documentElement.scrollWidth") <= 1024
    serious = [
        v["id"]
        for v in Axe().run(page).response["violations"]
        if v["impact"] in {"serious", "critical"}
    ]
    assert serious == []
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / "refused.png"), full_page=True)
    words = page.inner_text("body")

    # A Viewer on an admin page reads exactly the same words.
    _sign_in(cp, portal, admin=False)
    response = page.goto(f"{portal.base_url}/admin/manual-marks")
    assert response is not None
    assert response.status == 403
    assert page.inner_text("body") == words
