# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Finding a document by typing part of its name, folder or owner.

Every name, id and title here is made up. The rules under test:

* Every typed word must match somewhere in the document name (``_`` and ``-``
  read as spaces), its category or its owner's name, in any order.
* A Viewer never matches a confidential document, so an owner who has only
  confidential documents cannot be discovered by searching.
* The list says when it was cut off, and each row names the owner and date so
  documents with one name can be told apart.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import pytest

from app import cache

if TYPE_CHECKING:
    from pathlib import Path

    from httpx import AsyncClient

# Rows of id, name and type.
ENTITIES = [
    ("ent-alder", "Alder Holdings LLC"),
    ("ent-birch", "Birch Family Trust"),
    ("ent-cedar", "Cedar-Grove Rentals LLC"),
    ("ent-blank", "   "),
]

# Rows of id, name, category, owner id, date and confidential flag.
DOCS = [
    ("d-trust", "Smith Family Trust Agreement 2024.pdf", "Trusts", "ent-birch",
     "2024-05-01", 0),
    ("d-home", "Homeowners_Policy-2025.pdf", "Insurance", None, "2025-02-03", 0),
    ("d-op-a", "Operating Agreement.pdf", "LLCs", "ent-alder", "2020-01-15", 0),
    ("d-op-c", "Operating Agreement.pdf", "LLCs", "ent-cedar", "2021-06-30", 0),
    ("d-k1", "Schedule K-1.pdf", "Tax Returns", "ent-alder", None, 0),
    ("d-sealed", "Sealed Memo.pdf", "Personal records", "ent-blank", None, 1),
]  # fmt: skip


def _seed(path: Path, docs: list[tuple] = DOCS) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO entities (id, name, type, fetched_at) VALUES (?, ?, 'llc', ?)",
            [(entity_id, name, now) for entity_id, name in ENTITIES],
        )
        conn.executemany(
            "INSERT INTO documents (id, name, category, entity_id, document_date, "
            "is_confidential, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(*row, now) for row in docs],
        )
        conn.commit()


async def _ids(query: str, *, admin: bool = False) -> set[str]:
    rows = await cache.search_documents(query, include_confidential=admin)
    return {str(row["id"]) for row in rows}


@pytest.fixture
def seeded(portal_env: dict[str, str], tmp_db_path: Path) -> None:
    """Seed the made-up documents and owners."""
    del portal_env
    _seed(tmp_db_path)


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("trust smith", {"d-trust"}),
        ("2024 trust", {"d-trust"}),
        ("smith   family", {"d-trust"}),
        ("homeowners policy", {"d-home"}),
        ("homeowners_policy", {"d-home"}),
        ("policy 2025", {"d-home"}),
        ("insurance", {"d-home"}),
        ("insurance 2025", {"d-home"}),
        # The owner's name, on its own and with words from the file name.
        ("birch", {"d-trust"}),
        ("alder agreement", {"d-op-a"}),
        ("cedar grove operating", {"d-op-c"}),
        ("cedar-grove", {"d-op-c"}),
        ("k-1", {"d-k1"}),
        ("tax alder", {"d-k1"}),
        # One word that matches nothing rules the document out.
        ("trust zzzz", set()),
    ],
)
async def test_every_word_must_match_name_category_or_owner(
    query: str, expected: set[str]
) -> None:
    """Word order, separators and which field a word is in do not matter."""
    assert await _ids(query) == expected


@pytest.mark.usefixtures("seeded")
async def test_an_owner_id_is_never_searched() -> None:
    """Typing a stored id finds nothing."""
    assert await _ids("ent-alder") == set()


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("query", ["%", "\\", "a%b", "smith' OR '1'='1"])
async def test_wildcard_and_quote_characters_are_ordinary_text(query: str) -> None:
    """Typed text never widens the search or changes the SQL."""
    assert await _ids(query, admin=True) == set()


@pytest.mark.usefixtures("seeded")
async def test_words_past_the_cap_are_ignored() -> None:
    """A very long query is cut to the first ten words, not refused."""
    query = " ".join(["trust"] * 10 + ["zzzz"] * 500)
    assert await _ids(query) == {"d-trust"}


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("query", ["memo", "sealed", "personal", "personal records"])
async def test_viewer_never_matches_a_confidential_document(query: str) -> None:
    """The confidentiality rule is part of the same query as the words."""
    assert await _ids(query) == set()
    assert await _ids(query, admin=True) == {"d-sealed"}


async def test_viewer_cannot_discover_an_owner_of_only_confidential_documents(
    client: AsyncClient, viewer_headers: dict[str, str], tmp_db_path: Path
) -> None:
    """Searching a hidden owner's name shows neither document nor full name."""
    _seed(
        tmp_db_path,
        [("d-sealed", "Sealed Memo.pdf", "LLCs", "ent-birch", None, 1)],
    )
    async with client as ac:
        page = await ac.get("/documents?q=birch", headers=viewer_headers)
        fragment = await ac.get("/documents/search?q=birch", headers=viewer_headers)
    for response in (page, fragment):
        assert 'No documents match "birch".' in response.text
        assert "Birch Family Trust" not in response.text
        assert "Sealed Memo" not in response.text


def _rows(html: str) -> list[str]:
    """Return the visible text of each result row."""
    rows = re.findall(r"<li[^>]*>(.*?)</li>", html, flags=re.DOTALL)
    return [" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in rows]


@pytest.mark.usefixtures("seeded")
async def test_results_tell_same_named_documents_apart(
    client: AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """Each result names its owner and date beside the file name."""
    async with client as ac:
        response = await ac.get("/documents/search?q=operating", headers=viewer_headers)
    first, second = _rows(response.text)
    assert "Alder Holdings LLC" in first
    assert "January 15, 2020" in first
    assert "Cedar-Grove Rentals LLC" in second
    assert "June 30, 2021" in second
    assert "ent-alder" not in response.text.replace('href="', "")


def _many(count: int) -> list[tuple]:
    return [
        (f"d-{n:03}", f"Statement {n:03}.pdf", "Other", None, None, 0)
        for n in range(count)
    ]


@pytest.mark.parametrize(("count", "cut"), [(50, False), (51, True), (120, True)])
async def test_a_cut_off_list_says_so(
    client: AsyncClient,
    viewer_headers: dict[str, str],
    tmp_db_path: Path,
    count: int,
    cut: bool,  # noqa: FBT001  # parametrized expectation
) -> None:
    """Only fifty rows are listed, and the page says when there were more."""
    _seed(tmp_db_path, _many(count))
    async with client as ac:
        response = await ac.get("/documents/search?q=statement", headers=viewer_headers)
    assert len(_rows(response.text)) == 50
    note = "Showing the first 50. Add another word to narrow the list."
    assert (note in response.text) is cut


@pytest.mark.usefixtures("seeded")
async def test_no_match_says_what_to_try(
    client: AsyncClient, viewer_headers: dict[str, str]
) -> None:
    """A dead end offers the next step."""
    async with client as ac:
        response = await ac.get("/documents/search?q=zzzz", headers=viewer_headers)
    assert 'No documents match "zzzz".' in response.text
    assert "Try one word, or look in the folders below." in response.text
