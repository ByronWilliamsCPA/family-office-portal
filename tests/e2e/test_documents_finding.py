# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Finding a document on the tablet: folders, name search, and search inside.

A second copy of the app is started with a fuller, made-up library (the plan's
categories, a long folder, files with one name) and with document search
connected to a fake, so the pages can be driven without any model service.
Opt-in: run with ``pytest -m e2e --no-cov`` (README.md).
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect

from app.db import init_schema
from tests.e2e.conftest import (
    REPO_ROOT,
    SCREENSHOT_DIR,
    TEST_AUDIENCE,
    TEST_ISSUER,
    ConsolePage,
    PortalServer,
    _free_port,
    _wait_until_healthy,
    make_context,
)
from tests.e2e.test_tablet_pages import (
    _CLIPPED_TEXT_JS,
    _TARGETS_JS,
    MIN_TARGET_PX,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from playwright.sync_api import Browser, BrowserContext, Page

pytestmark = pytest.mark.e2e

LONG_OWNER = "Example Family Heritage and Legacy Holdings Limited Liability Company"
LONG_NAME = (
    "Example_Amended-and-Restated_Declaration_of_the_Example_Family_"
    "Irrevocable_Gift_Trust_Number_Two_2019.pdf"
)

# The app is started through this so that search answers from made-up passages.
_LAUNCHER = """
import sys, uvicorn
from app.routes import documents
from tests.unit.chat_fakes import FakeSearcher, doc_result
hits = (
    doc_result(
        "## Article 4\\n\\nThe trustee may distribute income to the beneficiaries "
        "each quarter, and principal for health or education.\\n\\n" * 4,
        document_id="trust-1", pages=(4, 5),
    ),
    doc_result("Distributions of the company are made yearly.",
               document_id="op-1", pages=(12, 12)),
    doc_result("A note with no page numbers.", document_id="other-1",
               pages=(None, None)),
)
documents.build_search_service = lambda: FakeSearcher(results=hits)
uvicorn.run("app.main:app", host="127.0.0.1", port=int(sys.argv[1]),
            log_level="warning")
"""

OWNERS = (
    ("own-h", "Example Holdings LLC"),
    ("own-t", "Example Family Trust"),
    ("own-r", "Example Rentals LLC"),
    ("own-l", LONG_OWNER),
)


def _documents() -> list[tuple[Any, ...]]:
    """Return (id, name, category, owner, date, confidential) rows."""
    rows: list[tuple[Any, ...]] = [
        ("will-1", "Example Will.pdf", "Estate Planning", None, "2022-03-01", 0),
        ("op-1", "Operating Agreement.pdf", "LLCs", "own-h", "2019-05-20", 0),
        ("op-2", "Operating Agreement.pdf", "LLCs", "own-r", "2021-07-11", 0),
        ("op-3", "Operating Agreement.pdf", "LLCs", "own-l", "2023-01-09", 0),
        ("trust-1", "Example Trust Agreement.pdf", "Trusts", "own-t",
         "2018-11-30", 0),
        ("trust-2", LONG_NAME, "Trusts", "own-t", "2019-02-14", 0),
        ("ins-1", "Example_Homeowners-Policy_2025.pdf", "Insurance", "own-r",
         "2025-02-01", 0),
        ("other-1", "Example Loose Note.pdf", "Other", None, None, 0),
        ("sealed-1", "Example Sealed Memo.pdf", "Personal records", "own-h",
         "2024-01-01", 1),
    ]  # fmt: skip
    rows += [
        (f"tax-{year}", f"Example Tax Return {year}.pdf", "Tax Returns", "own-h",
         f"{year + 1}-04-10", 0)
        for year in range(2012, 2025)
    ]  # fmt: skip
    return rows


def _seed(path: Path) -> None:
    init_schema(str(path))
    now = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO entities (id, name, type, fetched_at) VALUES (?, ?, 'llc', ?)",
            [(*owner, now) for owner in OWNERS],
        )
        conn.executemany(
            "INSERT INTO documents (id, name, category, entity_id, document_date, "
            "is_confidential, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(*row, now) for row in _documents()],
        )
        conn.commit()


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[PortalServer]:
    """Run the app over the made-up library with a fake document search."""
    work = tmp_path_factory.mktemp("library")
    db_path = work / "portal_cache.db"
    _seed(db_path)
    secret = secrets.token_hex(32)
    port = _free_port()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(work),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "AUTHENTIK_JWT_SECRET": secret,
        "AUTHENTIK_ISSUER": TEST_ISSUER,
        "AUTHENTIK_AUDIENCE": TEST_AUDIENCE,
        "SQLITE_PATH": str(db_path),
        "SCHEDULER_ENABLED": "false",
        "BACKEND_LLC_MANAGER_URL": "http://llc-manager.invalid",
        "BACKEND_LLC_MANAGER_API_KEY": secrets.token_urlsafe(16),
        # Only their presence matters: the fake replaces the clients.
        "EMBED_BASE_URL": "http://embed.invalid",
        "EMBED_API_KEY": secrets.token_urlsafe(16),
        "EMBEDDING_MODEL": "test-model",
        "QDRANT_URL": "http://qdrant.invalid",
        "QDRANT_API_KEY": secrets.token_urlsafe(16),
    }
    base_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-c", _LAUNCHER, str(port)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        _wait_until_healthy(base_url, proc)
        yield PortalServer(base_url, secret)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.fixture
def visit(
    browser: Browser, library: PortalServer, built_css: Path
) -> Iterator[Callable[..., ConsolePage]]:
    """Return ``visit(path, javascript=True)``: a Viewer's tablet page."""
    contexts: list[BrowserContext] = []

    def _visit(path: str, *, javascript: bool = True) -> ConsolePage:
        context = make_context(browser, library, built_css, javascript=javascript)
        contexts.append(context)
        opened = ConsolePage(context.new_page())
        response = opened.page.goto(f"{library.base_url}{path}", wait_until="load")
        assert response is not None
        assert response.status == 200, f"{path} answered {response.status}"
        return opened

    yield _visit
    for context in contexts:
        context.close()


PAGES = (
    pytest.param("/documents", id="folders"),
    pytest.param("/documents?view=entity", id="by-owner"),
    pytest.param("/documents?q=operating", id="name-search"),
    pytest.param("/documents?q=zzzz", id="no-match"),
    pytest.param("/documents/inside", id="inside-empty"),
    pytest.param("/documents/inside?q=trustee+distribute", id="inside-results"),
)


def _scrolls_sideways(page: Page) -> bool:
    return bool(
        page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
    )


@pytest.mark.parametrize("path", PAGES)
def test_finding_pages_suit_the_tablet(
    visit: Callable[..., ConsolePage],
    path: str,
    request: pytest.FixtureRequest,
) -> None:
    """Clean load, no sideways scroll, big targets, whole text, accessible."""
    opened = visit(path)
    page = opened.page
    assert opened.errors == []
    assert not _scrolls_sideways(page)
    assert page.evaluate(_CLIPPED_TEXT_JS) == []
    targets: list[dict[str, Any]] = page.evaluate(_TARGETS_JS)
    assert [t for t in targets if min(t["width"], t["height"]) < MIN_TARGET_PX] == []
    serious = [
        f"{v['id']}: {v['help']}"
        for v in Axe().run(page).response["violations"]
        if v["impact"] in {"serious", "critical"}
    ]
    assert serious == []
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    name = request.node.callspec.id
    page.screenshot(path=str(SCREENSHOT_DIR / f"finding-{name}.png"), full_page=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"finding-{name}-screen.png"))


@pytest.mark.parametrize("path", PAGES)
@pytest.mark.parametrize(
    ("width", "height"),
    [(512, 384), (320, 640)],
    ids=["zoomed-200-percent", "320-wide"],
)
def test_finding_pages_reflow_when_enlarged(
    visit: Callable[..., ConsolePage], path: str, width: int, height: int
) -> None:
    """Enlarged text never makes the page scroll sideways or squeeze a name."""
    page = visit(path).page
    page.set_viewport_size({"width": width, "height": height})
    assert not _scrolls_sideways(page)
    # A file name keeps a readable width instead of wrapping to a word a line.
    narrow = page.evaluate(
        "[...document.querySelectorAll('li a.underline')]"
        ".filter(a => a.getAttribute('href').includes('/preview'))"
        ".map(a => a.parentElement.getBoundingClientRect().width)"
        ".filter(w => w < 200)"
    )
    assert narrow == []


def test_search_box_outline_is_easy_to_see(
    visit: Callable[..., ConsolePage],
) -> None:
    """The box edge contrasts at least 3 to 1 with what is on both sides."""
    for path in ("/documents", "/documents/inside"):
        ratios: list[float] = visit(path).page.evaluate(
            """() => {
              const ctx = document.createElement('canvas').getContext('2d');
              const luminance = colour => {
                ctx.fillStyle = colour;
                ctx.fillRect(0, 0, 1, 1);
                const [r, g, b] = [...ctx.getImageData(0, 0, 1, 1).data]
                  .slice(0, 3).map(v => v / 255)
                  .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
                return 0.2126 * r + 0.7152 * g + 0.0722 * b;
              };
              const input = document.querySelector('input[type=search]');
              const box = getComputedStyle(input);
              const edge = luminance(box.borderTopColor);
              const sides = [box.backgroundColor,
                             getComputedStyle(document.body).backgroundColor];
              return sides.map(c => {
                const other = luminance(c);
                return (Math.max(edge, other) + 0.05) / (Math.min(edge, other) + 0.05);
              });
            }"""
        )
        assert min(ratios) >= 3, (path, ratios)


@pytest.mark.parametrize("javascript", [True, False], ids=["js", "no-js"])
def test_a_jump_link_reaches_a_folder_far_down_and_back_returns(
    visit: Callable[..., ConsolePage],
    library: PortalServer,
    javascript: bool,  # noqa: FBT001  # parametrized mode
) -> None:
    """One tap shows the last folders; Back goes back to the top of the list."""
    page = visit("/documents", javascript=javascript).page
    jumps = page.get_by_role("navigation", name="Jump to a folder")
    last = page.get_by_role("heading", name="Other")
    expect(last).not_to_be_in_viewport()
    jumps.get_by_role("link", name="Other (1)").click()
    expect(last).to_be_in_viewport()
    page.go_back()
    expect(page).to_have_url(f"{library.base_url}/documents")
    expect(jumps).to_be_in_viewport()


@pytest.mark.parametrize(
    "earlier", [[], ["Estate Planning (1)"]], ids=["from-the-top", "from-a-folder"]
)
def test_back_after_a_jump_reloads_from_where_the_address_points(
    visit: Callable[..., ConsolePage], earlier: list[str]
) -> None:
    """The page is where Back is going before htmx reloads it.

    htmx calls ``location.reload()`` inside ``popstate``, before the browser
    has restored the position, so a page still scrolled down can come back
    that way. A listener added here runs after htmx's and sees where it was:
    at the top, or at the folder the address names.
    """
    page = visit("/documents").page
    jumps = page.get_by_role("navigation", name="Jump to a folder")
    for link in [*earlier, "Other (1)"]:
        jumps.get_by_role("link", name=link).click()
    expect(page.get_by_role("heading", name="Other")).to_be_in_viewport()
    page.evaluate(
        "addEventListener('popstate', () => { "
        "const at = document.getElementById(location.hash.slice(1)); "
        "sessionStorage.setItem('reloaded-from', "
        "String(Math.round(at ? at.getBoundingClientRect().top : scrollY))) })"
    )
    page.go_back()
    page.wait_for_function("sessionStorage.getItem('reloaded-from') !== null")
    assert page.evaluate("sessionStorage.getItem('reloaded-from')") == "0"


def test_back_after_a_jump_and_a_search_shows_what_the_address_says(
    visit: Callable[..., ConsolePage], library: PortalServer
) -> None:
    """A jump link must not leave old search results on a page Back returns to."""
    opened = visit("/documents")
    page = opened.page
    page.get_by_role("navigation", name="Jump to a folder").get_by_role(
        "link", name="Other (1)"
    ).click()
    box = page.locator("input[name='q']")
    box.press_sequentially("insurance")
    expect(page).to_have_url(re.compile(r"q=insurance"))
    page.go_back()
    expect(page).to_have_url(f"{library.base_url}/documents")
    expect(box).to_have_value("")
    expect(page.locator("#search-results")).to_be_empty()
    assert opened.errors == []


def test_jump_links_still_work_after_switching_views(
    visit: Callable[..., ConsolePage],
) -> None:
    """The folders swapped in by the view switch have their own links."""
    opened = visit("/documents?view=entity")
    page = opened.page
    page.get_by_role("link", name="By category").click()
    jumps = page.get_by_role("navigation", name="Jump to a folder")
    jumps.get_by_role("link", name="Insurance (1)").click()
    expect(page.get_by_role("heading", name="Insurance")).to_be_in_viewport()
    page.go_back()
    expect(page.locator("h1")).to_have_text("Documents")
    expect(jumps).to_be_visible()
    assert opened.errors == []


@pytest.mark.parametrize("javascript", [True, False], ids=["js", "no-js"])
def test_search_inside_is_reached_by_its_button(
    visit: Callable[..., ConsolePage],
    library: PortalServer,
    javascript: bool,  # noqa: FBT001  # parametrized mode
) -> None:
    """Type once, press the button, and open the page that matched."""
    opened = visit("/documents", javascript=javascript)
    page = opened.page
    page.get_by_label("Find a document by name").fill("trustee distribute")
    page.get_by_role("button", name="Search inside documents").click()
    expect(page).to_have_url(re.compile(r"/documents/inside\?q=trustee\+distribute"))
    expect(page.locator("h1")).to_have_text("Search inside documents")
    results = page.locator("#inside-results")
    expect(results.get_by_role("link").first).to_have_attribute(
        "href", "/documents/trust-1/preview#page=4"
    )
    expect(results).to_contain_text("The trustee may distribute income")
    expect(results).not_to_contain_text("##")
    page.go_back()
    expect(page).to_have_url(f"{library.base_url}/documents")
    assert opened.errors == []


@pytest.mark.parametrize("javascript", [True, False], ids=["js", "no-js"])
def test_typing_and_enter_never_search_inside(
    visit: Callable[..., ConsolePage],
    javascript: bool,  # noqa: FBT001  # parametrized mode
) -> None:
    """Only the button asks the search service; Enter is a name search."""
    opened = visit("/documents", javascript=javascript)
    page = opened.page
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url))
    box = page.get_by_label("Find a document by name")
    box.press_sequentially("operating")
    box.press("Enter")
    expect(page).to_have_url(re.compile(r"/documents\?q=operating"))
    expect(page.locator("#search-results")).to_contain_text("Example Rentals LLC")
    assert [url for url in asked if "/documents/inside" in url] == []
