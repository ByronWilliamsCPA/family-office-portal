# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""What a person sees first on Home, the size of the chart, and narrow screens.

Uses the running app and made-up data from ``conftest.py``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.e2e.conftest import ConsolePage, PortalServer

pytestmark = pytest.mark.e2e

# What the chart really drew, read back from Chart.js itself.
_CHART_JS = """() => {
  const canvas = document.querySelector('[data-trend-chart] canvas');
  const chart = Chart.getChart(canvas);
  const x = chart.scales.x;
  return {
    height: canvas.getBoundingClientRect().height,
    days: x.ticks.map(t => x.getLabelForValue(t.value)),
    rotation: x.labelRotation,
    xSize: x.options.ticks.font?.size,
    ySize: chart.scales.y.options.ticks.font?.size,
  };
}"""


@pytest.mark.parametrize("path", ["/", "/finances"])
def test_the_chart_is_short_and_its_days_are_easy_to_read(
    open_page: Callable[..., ConsolePage], portal: PortalServer, path: str
) -> None:
    """About a third of the screen, with level "Oct 5" labels in 16 pixel type."""
    cp = open_page()
    cp.page.goto(f"{portal.base_url}{path}", wait_until="load")
    cp.page.wait_for_selector("[data-trend-chart] canvas", state="visible")
    drawn: dict[str, Any] = cp.page.evaluate(_CHART_JS)
    assert 240 <= drawn["height"] <= 272, drawn
    assert drawn["days"], drawn
    for day in drawn["days"]:
        assert re.fullmatch(r"[A-Z][a-z]{2} [1-9]\d?", day), drawn
    assert drawn["rotation"] == 0, drawn
    assert (drawn["xSize"], drawn["ySize"]) == (16, 16), drawn
    assert cp.errors == []


def _top(cp: ConsolePage, selector: str) -> dict[str, float]:
    """Return where an element sits on the page before any scrolling."""
    box = cp.page.locator(selector).bounding_box()
    assert box is not None, selector
    return box


def test_the_total_and_coming_up_share_the_first_screen(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """Money on the left, dates on the right, both seen without scrolling."""
    cp = open_page()
    cp.page.goto(f"{portal.base_url}/")
    total = _top(cp, 'section[aria-labelledby="totals-heading"]')
    dates = _top(cp, 'section[aria-labelledby="upcoming-heading"]')
    assert total["y"] == dates["y"]
    assert total["x"] < dates["x"]
    assert dates["y"] + 200 < 768
    documents = _top(cp, 'section[aria-labelledby="recent-heading"]')
    question = _top(cp, 'section[aria-labelledby="chat-heading"]')
    money = _top(cp, 'section[aria-labelledby="held-heading"]')
    assert dates["y"] < documents["y"] < question["y"] < money["y"]


@pytest.mark.parametrize("javascript", [True, False])
def test_ask_a_question_is_reachable_from_the_top_of_home(
    open_page: Callable[..., ConsolePage], portal: PortalServer, *, javascript: bool
) -> None:
    """A link beside the heading jumps to the question box."""
    cp = open_page(javascript=javascript)
    cp.page.goto(f"{portal.base_url}/")
    link = cp.page.get_by_role("link", name="Ask a question")
    box = link.bounding_box()
    assert box is not None
    assert box["y"] + box["height"] < 300
    assert box["height"] >= 44
    link.click()
    expect(cp.page.locator("#chat-heading")).to_be_in_viewport()


# 512x384 is the tablet screen at twice the size; 320 wide is the narrowest a
# page must reflow to (WCAG 1.4.10).
@pytest.mark.parametrize(("width", "height"), [(512, 384), (320, 568)])
@pytest.mark.parametrize("path", ["/", "/entities/ent-alpha", "/entities/ent-long"])
def test_no_sideways_scrolling_when_enlarged(
    open_page: Callable[..., ConsolePage],
    portal: PortalServer,
    path: str,
    width: int,
    height: int,
) -> None:
    """Text wraps; nothing pushes the page wider than the screen."""
    cp = open_page()
    cp.page.set_viewport_size({"width": width, "height": height})
    cp.page.goto(f"{portal.base_url}{path}", wait_until="load")
    cp.page.evaluate(
        "document.querySelectorAll('details').forEach(d => { d.open = true; })"
    )
    assert cp.page.evaluate("document.documentElement.scrollWidth") <= width


def test_a_long_file_name_keeps_room_to_be_read_on_a_narrow_screen(
    open_page: Callable[..., ConsolePage], portal: PortalServer
) -> None:
    """Download drops below the name instead of squeezing it into a column."""
    cp = open_page()
    cp.page.set_viewport_size({"width": 320, "height": 568})
    cp.page.goto(f"{portal.base_url}/entities/ent-long", wait_until="load")
    name = _top(cp, "main li a >> nth=0")
    download = _top(cp, "main li a >> nth=1")
    assert name["width"] >= 180, name
    assert download["y"] >= name["y"] + name["height"]
