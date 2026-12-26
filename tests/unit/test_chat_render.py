# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Tests for answer and citation rendering (app.chat.render)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.chat.prompt import passage_label
from app.chat.render import (
    LINK_REMOVED,
    Citation,
    answer_paragraphs,
    citations,
    preview_url,
)
from tests.unit.chat_fakes import doc_result, tax_result

if TYPE_CHECKING:
    from app.retrieval.search import SearchResult


def test_markdown_image_is_dropped() -> None:
    """A markdown image leaves no trace of its address."""
    out = answer_paragraphs("Before ![chart](https://evil.example/x.png) after")
    assert out == ("Before  after",)


def test_markdown_link_keeps_only_its_words() -> None:
    """A markdown link becomes its text."""
    out = answer_paragraphs("See [the deed](https://evil.example/deed) now.")
    assert out == ("See the deed now.",)


def test_bare_urls_are_replaced() -> None:
    """Web addresses and script URLs are replaced with a note."""
    out = answer_paragraphs(
        "Visit https://evil.example/a?b=c or www.evil.example or javascript:alert(1)"
    )
    assert out == (f"Visit {LINK_REMOVED} or {LINK_REMOVED} or {LINK_REMOVED}",)


def test_reference_style_link_definitions_are_removed() -> None:
    """A reference link definition line is dropped."""
    out = answer_paragraphs("Text [x][1].\n\n[1]: https://evil.example")
    assert out == ("Text [x][1].",)


def test_bracketed_answer_lines_that_are_not_links_are_kept() -> None:
    """A bracketed label followed by prose is answer text, not a link target."""
    out = answer_paragraphs("[Important]: file Form 1065\n[Note]: see the deed")
    assert out == ("[Important]: file Form 1065\n[Note]: see the deed",)


def test_reference_definitions_with_each_scheme_are_removed() -> None:
    """Only lines whose target looks like an address are dropped."""
    text = "\n".join(
        [
            "Keep this.",
            "[a]: https://evil.example/x",
            "[b]: <javascript:alert(1)>",
            "[c]: www.evil.example",
            "[d]: /internal/path",
            "  [e]: mailto:a@evil.example",
        ]
    )
    assert answer_paragraphs(text) == ("Keep this.",)


def test_reference_definition_does_not_swallow_following_paragraphs() -> None:
    """The definition match stops at the end of its own line."""
    out = answer_paragraphs("[a]: https://evil.example\n\nNext paragraph.")
    assert out == ("Next paragraph.",)


def test_paragraphs_split_on_blank_lines() -> None:
    """Blank lines separate paragraphs; single newlines stay inside one."""
    out = answer_paragraphs("One\nline two\n\n\nThree\n   \n")
    assert out == ("One\nline two", "Three")


def test_html_is_left_for_the_template_to_escape() -> None:
    """HTML text is kept as text (autoescaping makes it harmless)."""
    assert answer_paragraphs("<b>bold</b>") == ("<b>bold</b>",)


def test_preview_url_points_at_the_cited_page() -> None:
    """A document citation links to its preview at the first cited page."""
    result = doc_result("x", document_id="doc 1/a", pages=(7, 8))
    assert preview_url(result.citation) == "/documents/doc%201%2Fa/preview#page=7"


def test_preview_url_without_page_or_id() -> None:
    """No page gives no fragment; no id gives no link."""
    no_page = doc_result("x", pages=(None, None))
    assert preview_url(no_page.citation) == "/documents/doc-1/preview"
    no_id = doc_result("x", document_id="")
    assert preview_url(no_id.citation) is None


def test_citations_link_documents_and_label_tax_law() -> None:
    """Documents get a preview link; tax law gets its number and title only."""
    out = citations([doc_result("a"), doc_result("b"), tax_result("c")])
    assert out == (
        Citation(
            label="Operating Agreement (January 2, 2026), page 3",
            href="/documents/doc-1/preview#page=3",
        ),
        Citation(label='Tax law reference 4.4, "Gifts"', href=None),
    )


@pytest.mark.parametrize(
    ("stored", "label"),
    [
        ("2024-03-01", "Trust Agreement (March 1, 2024), page 3"),
        ("2024-03-01T00:00:00", "Trust Agreement (March 1, 2024), page 3"),
        # A date the backend sent badly is left out, never shown raw.
        ("2024-13-99", "Trust Agreement, page 3"),
        ("last spring", "Trust Agreement, page 3"),
        ("", "Trust Agreement, page 3"),
        (None, "Trust Agreement, page 3"),
    ],
)
def test_document_labels_carry_the_date_when_it_is_one(
    stored: str | None, label: str
) -> None:
    """Two versions with one title are told apart by their dates."""
    result = doc_result("x", title="Trust Agreement", document_date=stored)
    assert passage_label(result) == label
    assert citations([result])[0].label == label


def _named(answer: str, *results: SearchResult) -> list[str]:
    return [c.label for c in citations(results, answer) if c.named]


@pytest.mark.parametrize(
    "answer",
    [
        "Paid quarterly (Operating Agreement, page 3).",
        "The operating agreement says they are paid quarterly.",
    ],
)
def test_only_the_sources_the_answer_names_are_marked(answer: str) -> None:
    """A passage that was only searched is not presented as a source."""
    results = (
        doc_result("a", document_date=None),
        doc_result("b", title="Insurance Policy", document_id="doc-2"),
        tax_result("c"),
    )
    assert _named(answer, *results) == ["Operating Agreement, page 3"]
    assert len(citations(results, answer)) == 3


def test_a_longer_title_does_not_mark_the_shorter_one_inside_it() -> None:
    """ "Family Trust Agreement" in an answer is not the "Trust Agreement"."""
    results = (
        doc_result("a", title="Trust Agreement", document_date=None),
        doc_result("b", title="Family Trust Agreement.pdf", document_date=None),
    )
    assert _named("See the Family Trust Agreement.", *results) == [
        "Family Trust Agreement.pdf, page 3"
    ]


def test_the_date_in_the_answer_picks_the_version() -> None:
    """With two versions, the dated one the answer cites is the one named."""
    old = doc_result("a", title="Trust Agreement", document_date="2009-05-01")
    new = doc_result("b", title="Trust Agreement", document_date="2024-03-01")
    assert _named(
        "Blake is successor (Trust Agreement (March 1, 2024), page 3).", old, new
    ) == ["Trust Agreement (March 1, 2024), page 3"]
    # Without a date the answer could mean either, so both are listed.
    assert len(_named("The Trust Agreement names Blake.", old, new)) == 2


def test_a_one_word_title_needs_to_be_cited_to_count() -> None:
    """A document called "Will" is not named by the word "will"."""
    will = doc_result("a", title="Will", document_date=None)
    assert _named("The trustee will pay quarterly.", will) == []
    assert _named("See (Will, page 3).", will) == ["Will, page 3"]


@pytest.mark.parametrize(
    ("answer", "count"),
    [
        ('See Tax law reference 4.4, "Gifts".', 1),
        ("The exclusion applies (4.4).", 1),
        ("The gift was $4.4 million, or 14.4 percent.", 0),
        ("The rate was 4.4 percent on 4.4 million dollars.", 0),
        ("Gifts are discussed in general.", 0),
    ],
)
def test_a_tax_law_source_is_named_by_its_reference_number(
    answer: str, count: int
) -> None:
    """The number marks it; a figure that looks like the number does not."""
    assert len(_named(answer, tax_result("c"))) == count


@pytest.mark.parametrize(
    ("answer", "count"),
    [
        ("Section 4.4 of the Operating Agreement says it is paid quarterly.", 0),
        ("Under paragraph 4.4 the manager decides.", 0),
        ("The lot is 4.4 acres.", 0),
        ("Article 4.4 (Gifts to members) of the agreement covers this.", 0),
        ("See (Section 4.4 of the Operating Agreement).", 0),
        ('The heading reads "4.4: Gifts" in the agreement.', 0),
        ("See reference 4.4.", 1),
        ("That is covered [4.4].", 1),
        ("The exclusion applies (see 4.4).", 1),
        ('Tax law 4.4, "Gifts" covers this.', 1),
    ],
)
def test_a_section_number_is_not_a_tax_law_reference(answer: str, count: int) -> None:
    """Family documents number their sections the same way."""
    assert len(_named(answer, tax_result("c"))) == count


@pytest.mark.parametrize(
    "answer",
    [
        "```Yes, distributions are quarterly.```",
        "~~~ about $5,000 is held back.",
        "```Yes```",
    ],
)
def test_a_one_line_answer_inside_fence_marks_is_not_erased(answer: str) -> None:
    """Only a line that is nothing but a fence is dropped."""
    out = answer_paragraphs(answer)
    assert len(out) == 1
    assert "`" not in out[0]
    assert any(word in out[0] for word in ("Yes", "$5,000"))


@pytest.mark.parametrize("fence", ["```", "~~~", "```text", "  ``` python  "])
def test_fence_lines_are_still_dropped(fence: str) -> None:
    """A real fenced block loses its two fence lines."""
    closing_fence = fence.strip()[:3]
    out = answer_paragraphs(f"{fence}\nLine one\n{closing_fence}")
    assert out == ("Line one",)


def test_markdown_marks_are_stripped_without_rendering_anything() -> None:
    """A reader must not see hash marks, asterisks, backticks or rule rows."""
    out = answer_paragraphs(
        "## Answer\n\n**Distributions** are made __quarterly__:\n\n"
        "```text\nSee `Section 4`.\n```\n\n"
        "| Account | Balance |\n|:---|---:|\n| Checking | $1 |"
    )
    assert out == (
        "Answer",
        "Distributions are made quarterly:",
        "See Section 4.",
        "| Account | Balance |\n| Checking | $1 |",
    )


@pytest.mark.parametrize(
    "text",
    [
        "- first item\n- second item",
        "Rated *about* 4* stars.",
        "#1 priority is the deed.",
        "Account ****1234 and ****5678.",
        "Sign here: __________ and date: ______",
        "Keep __init__ay and file_name__x as written.",
        "2 ** 3 is 8, and 4 ** 2 is 16.",
    ],
)
def test_ordinary_text_that_looks_a_little_like_markdown_is_left_alone(
    text: str,
) -> None:
    """Only whole marks are removed, so figures and blanks survive."""
    assert answer_paragraphs(text) == (text,)


def test_links_hidden_inside_marks_are_still_removed() -> None:
    """Stripping marks must not let an address through."""
    out = answer_paragraphs("**https://evil.example/a** and `www.evil.example`")
    assert out == (f"{LINK_REMOVED} and {LINK_REMOVED}",)


def test_a_tax_law_citation_does_not_credit_a_document_with_its_title() -> None:
    """A tax-law entry and a family document can share an ordinary title."""
    document = doc_result(
        "a", title="Power of Attorney.pdf", document_date="2019-05-01"
    )
    law = tax_result("b", title="Power of Attorney")
    answer = (
        "A power of attorney lets someone act for you "
        '(Tax law reference 4.4, "Power of Attorney").'
    )
    assert _named(answer, document, law) == [passage_label(law)]
    cited = "See (Power of Attorney.pdf (May 1, 2019), page 3)."
    assert passage_label(document) in _named(cited, document, law)


@pytest.mark.parametrize(
    "line",
    ["|---|---|", "| :--- | ---: |", "--- | ---", "  |-|  "],
)
def test_a_table_rule_row_is_dropped(line: str) -> None:
    """The row of dashes under a table's heading says nothing."""
    assert answer_paragraphs(f"Heading\n{line}\nCell") == ("Heading\nCell",)


@pytest.mark.parametrize(
    "line",
    ["Stocks - bonds | cash", "| - 12 |", "---", "|  |", "| - | |"],
)
def test_a_line_with_more_than_rule_marks_is_kept(line: str) -> None:
    """Only a row whose every cell is dashes goes; a dash beside a blank stays."""
    out = answer_paragraphs(f"Heading\n{line}\nCell")
    assert line.strip() in out[0]
