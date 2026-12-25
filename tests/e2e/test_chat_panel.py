# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The question panel in a real browser at tablet size.

These check what only a browser can: whether the controls can be seen, what
the waiting note does before and during a question, and where the page lands
when a question is sent without JavaScript. The model and search addresses in
these tests are unreachable, so a sent question ends in the plain "search is
down" answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import SCREENSHOT_DIR

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Page, Route

    from tests.e2e.conftest import ConsolePage, PortalServer

pytestmark = pytest.mark.e2e

# WCAG 1.4.11: the edge that shows where a control is.
MIN_EDGE_CONTRAST = 3.0
WAITING = "Working on it"

# Contrast of a border against the white panel. The colour goes through a
# canvas because the stylesheet writes colours in a form that is not RGB.
_EDGE_CONTRAST = """
([selector, pseudo]) => {
  const style = getComputedStyle(document.querySelector(selector), pseudo);
  if (parseFloat(style.borderTopWidth) === 0) { return 0; }
  const context = document.createElement("canvas").getContext("2d");
  context.fillStyle = "#ffffff";
  context.fillRect(0, 0, 1, 1);
  context.fillStyle = style.borderTopColor;
  context.fillRect(0, 0, 1, 1);
  const [r, g, b] = context.getImageData(0, 0, 1, 1).data;
  const linear = (v) => {
    const c = v / 255;
    return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  };
  const light = 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
  return 1.05 / (light + 0.05);
}
"""


def _picture(page: Page, name: str) -> None:
    """Save the window as a picture, for a person to look at."""
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"chat-{name}.png"))


def _home(
    open_page: Callable[..., ConsolePage],
    portal: PortalServer,
    *,
    javascript: bool = True,
) -> Page:
    page = open_page(admin=True, javascript=javascript).page
    page.goto(f"{portal.base_url}/")
    return page


@pytest.mark.parametrize(
    ("selector", "pseudo"),
    [("#chat-question", None), ("#chat-image", "::file-selector-button")],
    ids=["question-box", "picture-button"],
)
def test_the_box_and_the_picture_button_have_an_edge_that_can_be_seen(
    open_page: Callable[..., ConsolePage],
    portal: PortalServer,
    selector: str,
    pseudo: str | None,
) -> None:
    """A faint outline does not look like somewhere to type or something to tap."""
    page = _home(open_page, portal)
    ratio = page.evaluate(_EDGE_CONTRAST, [selector, pseudo])
    assert ratio >= MIN_EDGE_CONTRAST, f"contrast {ratio:.2f} to 1"


def test_nothing_says_it_is_working_until_a_question_is_sent(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """While one is running the note shows and the button looks switched off."""
    page = _home(open_page, portal)
    note = page.get_by_text(WAITING)
    button = page.get_by_role("button", name="Ask")
    expect(note).to_be_hidden()
    held: list[Route] = []
    page.route("**/chat/ask", held.append)
    page.get_by_label("Your question").fill("What is the total balance?")
    button.click()
    expect(note).to_be_visible()
    expect(note).to_have_css("opacity", "1")
    expect(button).to_be_disabled()
    expect(button).to_have_css("opacity", "0.5")
    _picture(page, "waiting")
    held[0].abort()
    expect(note).to_be_hidden()
    expect(button).to_have_css("opacity", "1")


def test_without_javascript_the_reply_opens_at_the_answer(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """No waiting note, and the page lands where the answer is."""
    page = _home(open_page, portal, javascript=False)
    expect(page.get_by_text(WAITING)).to_be_hidden()
    page.get_by_label("Your question").fill("What is the total balance?")
    page.get_by_role("button", name="Ask").click()
    expect(page).to_have_url(f"{portal.base_url}/chat/ask#chat-heading")
    answer = page.get_by_role("article", name="Answer")
    expect(answer).to_be_in_viewport()
    # Search is down here, so the balance still shows with a way onwards.
    expect(answer).to_contain_text("All US dollar accounts")
    expect(answer.get_by_role("link", name="Finances")).to_be_visible()
    _picture(page, "reply-without-javascript")
