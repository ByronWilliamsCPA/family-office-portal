# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Every page again at 1366x768, the larger of the two tablet sizes.

``test_tablet_pages.py`` checks each page fully at 1024x768. Only what can
differ on a wider screen is repeated here: sideways scrolling, clipped text
and the size of tap targets.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.e2e.test_tablet_pages import (
    _CLIPPED_TEXT_JS,
    _TARGETS_JS,
    MIN_TARGET_PX,
    PAGE_PARAMS,
    _load,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.e2e.conftest import ConsolePage, PortalServer
    from tests.e2e.test_tablet_pages import PageSpec

pytestmark = pytest.mark.e2e

WIDTH = 1366


@pytest.mark.parametrize("spec", PAGE_PARAMS)
def test_page_fits_the_larger_tablet(
    open_page: Callable[..., ConsolePage], portal: PortalServer, spec: PageSpec
) -> None:
    """Nothing scrolls sideways, is cut off, or is too small to tap."""
    page = _load(open_page, portal, spec, expand=True).page
    page.set_viewport_size({"width": WIDTH, "height": 768})
    assert page.evaluate("window.innerWidth") == WIDTH
    assert page.evaluate("document.documentElement.scrollWidth") <= WIDTH
    assert page.evaluate(_CLIPPED_TEXT_JS) == []
    targets: list[dict[str, Any]] = page.evaluate(_TARGETS_JS)
    assert [t for t in targets if min(t["width"], t["height"]) < MIN_TARGET_PX] == []
