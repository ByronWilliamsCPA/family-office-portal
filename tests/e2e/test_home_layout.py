# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""What a person sees first on Home, the size of the chart, and narrow screens.

Uses the running app and made-up data from ``conftest.py``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest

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
