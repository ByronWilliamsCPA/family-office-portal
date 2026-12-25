# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Turn a model answer and its search results into what the page shows.

The answer is shown as plain text: no markdown is rendered. The marks a
reader would see as stray symbols are removed (heading hashes, paired ``**``
and ``__``, backticks and table rule rows), markdown images are dropped,
markdown links keep only their words, reference-style link definitions
(``[1]: https://...``) are removed, and bare web addresses are replaced.
Jinja's autoescaping then turns any HTML the model wrote into visible text.
The only links on the answer are the portal's own citation
links, built here from search results, never from model text.

#CRITICAL: security: a model answer cannot place a live link, image or HTML
on the page. #VERIFY: tests/integration/test_chat_route.py
::test_model_links_images_and_html_are_not_rendered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.chat.balances import names_in, word_run
from app.chat.prompt import clean_label, document_date, kept_results, passage_label
from app.document_files import document_url
from app.retrieval.search import DocumentCitation, TaxLawCitation

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.retrieval.search import SearchResult

# Stray markdown marks. Only whole lines and matched pairs go, so a masked
# account number or a blank signature line is left as written.
# Only the fence and a language word. A line with more on it is answer text
# someone wrapped in fence marks, and dropping it would lose the answer.
_FENCE_LINE = re.compile(
    r"^[ \t]*(?:```|~~~)[ \t]*[\w+-]*[ \t]*(?:\n|\Z)", re.MULTILINE
)
# A line made only of the marks that draw a table's rule, with at least one bar
# and one dash.
_TABLE_RULE = re.compile(r"^(?=[^\n]*\|)(?=[^\n]*-)[ \t|:-]+(?:\n|\Z)", re.MULTILINE)
_HEADING_MARK = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.MULTILINE)
_BOLD = re.compile(r"(?<![\w*])\*\*(?=[^\s*])([^\n]+?)(?<=[^\s*])\*\*(?![\w*])")
_UNDERLINED = re.compile(r"(?<!\w)__(?=[^\s_])([^\n]+?)(?<=[^\s_])__(?!\w)")
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
# A reference-style link definition, ``[label]: target``, whose target looks
# like an address. A line such as ``[Important]: file Form 1065`` is answer
# text and stays. ``[ \t]`` rather than ``\s`` keeps the match from running
# across blank lines.
_REF_LINK_DEF = re.compile(
    r"^[ \t]*\[[^\]]+\]:[ \t]*<?"
    r"(?:[a-z][a-z0-9+.-]*://|(?:javascript|data|mailto|file|tel):|www\.|/)"
    r".*$",
    re.MULTILINE | re.IGNORECASE,
)
_URL = re.compile(r"\b(?:https?|ftp|file|data|javascript):\S+", re.IGNORECASE)
_WWW = re.compile(r"\bwww\.\S+", re.IGNORECASE)
_BLANK_LINES = re.compile(r"\n\s*\n")
# Left off titles and answers before comparing them: the portal's document
# names often end in one, and an answer may or may not repeat it.
_FILE_SUFFIX = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|txt|rtf|jpe?g|png|tiff?|heic)\b", re.IGNORECASE
)
LINK_REMOVED = "[link removed]"


@dataclass(frozen=True)
class Citation:
    """One source shown under an answer.

    Attributes:
        label (str): Title and pages, or tax-law reference and title.
        href (str | None): Portal preview link for a document, else None.
        named (bool): True when the answer names this source.
    """

    label: str
    href: str | None
    named: bool = False


def _without_marks(text: str) -> str:
    for line_of_marks in (_FENCE_LINE, _TABLE_RULE, _HEADING_MARK):
        text = line_of_marks.sub("", text)
    for pair in (_BOLD, _UNDERLINED):
        text = pair.sub(r"\1", text)
    return text.replace("`", "")


def answer_paragraphs(answer: str) -> tuple[str, ...]:
    """Strip marks, links and images from an answer and split it into paragraphs.

    Args:
        answer (str): Model answer text.

    Returns:
        tuple[str, ...]: Plain-text paragraphs, still unescaped (the template
        escapes them).
    """
    # Marks first: an address that was wrapped in them is then removed too.
    text = _MD_IMAGE.sub("", _without_marks(answer))
    text = _MD_LINK.sub(r"\1", text)
    text = _REF_LINK_DEF.sub("", text)
    text = _URL.sub(LINK_REMOVED, text)
    text = _WWW.sub(LINK_REMOVED, text)
    paragraphs = (p.strip() for p in _BLANK_LINES.split(text))
    return tuple(p for p in paragraphs if p)


def preview_url(citation: DocumentCitation) -> str | None:
    """Return the portal's preview link for a cited document.

    Args:
        citation (DocumentCitation): A family-document citation.

    Returns:
        str | None: ``/documents/<id>/preview``, with ``#page=N`` when the
        page is a positive whole number; None when the document id is
        missing.
    """
    if not citation.document_id:
        return None
    return document_url(citation.document_id, "preview", citation.page_start)


def _title_forms(
    citation: DocumentCitation, law_titles: set[str]
) -> tuple[str, tuple[str, ...], str]:
    """Return the ways an answer could name a document, as word runs.

    A one-word title such as "Will" is an ordinary word too, and a title a
    tax-law entry also has ("Power of Attorney") may mean that entry, so
    either counts only when it is cited with a page or its date.

    Args:
        citation (DocumentCitation): A family-document citation.
        law_titles (set[str]): Titles of the tax-law entries searched.

    Returns:
        tuple[str, tuple[str, ...], str]: The title, the forms that name it
        without a date, and the title with its date (empty when undated).
    """
    title = word_run(_FILE_SUFFIX.sub("", clean_label(citation.title or ""))).strip()
    if not title:
        return "", (), ""
    date = word_run(document_date(citation)).strip()
    shared = " " not in title or title in law_titles
    plain = (f"{title} page", f"{title} pages") if shared else (title,)
    return title, plain, f"{title} {date}" if date else ""


def _number_named(number: str, answer: str) -> bool:
    if not number:
        return False
    # Family documents number their sections the same way ("Section 4.4"), so
    # a number counts only when it is cited as a tax-law source. A whole number
    # in brackets is usually a list marker, so it needs the words.
    lead = r"\b(?:reference|ref\.?|tax[ -]law)\s+"
    if not number.isdigit():
        lead = rf"(?:{lead}|[(\[]\s*(?:see\s+)?)"
    # Not part of a longer number or a money or percentage figure.
    figure = r"[\w%]|[.,]\d|\s*(?:percent|thousand|million|billion)\b"
    pattern = rf"{lead}{re.escape(number)}(?!{figure})"
    return re.search(pattern, answer, re.IGNORECASE) is not None


def _named_in(results: Sequence[SearchResult], answer: str) -> list[bool]:
    """Say for each result whether the answer names its source.

    A document is named by its title, a tax-law passage by its reference
    number, written as a reference or in brackets. When the answer gives a
    title with a date, only the versions with a date it gave count for that
    title.

    Args:
        results (Sequence[SearchResult]): Search results, best first.
        answer (str): The answer as the page shows it.

    Returns:
        list[bool]: One flag per result, in order.
    """
    law_titles = {
        word_run(clean_label(r.citation.title or "")).strip()
        for r in results
        if isinstance(r.citation, TaxLawCitation)
    }
    forms = [
        _title_forms(r.citation, law_titles)
        if isinstance(r.citation, DocumentCitation)
        else ("", (), "")
        for r in results
    ]
    needles = [needle for _, plain, dated in forms for needle in (*plain, dated)]
    found = names_in(needles, _FILE_SUFFIX.sub("", answer))
    dated_titles = {title for title, _, dated in forms if dated in found}
    named: list[bool] = []
    for result, (title, plain, dated) in zip(results, forms, strict=True):
        citation = result.citation
        if isinstance(citation, TaxLawCitation):
            number = clean_label(citation.subtopic_id or "")
            named.append(_number_named(number, answer))
        elif title in dated_titles:
            named.append(dated in found)
        else:
            named.append(any(needle in found for needle in plain))
    return named


def citations(
    results: Sequence[SearchResult], answer: str = ""
) -> tuple[Citation, ...]:
    """Build the source list shown under an answer, without duplicates.

    Only passages the model was shown are listed (the same ones the prompt
    keeps), so every source here had its text in the prompt. The list is the
    passages searched for the answer; ``named`` marks the ones the answer
    mentions, so the page does not present the rest as where it came from.

    Args:
        results (Sequence[SearchResult]): Search results, best first.
        answer (str): The answer as the page shows it.

    Returns:
        tuple[Citation, ...]: One entry per distinct label and link.
    """
    shown = kept_results(results)
    out: dict[tuple[str, str | None], Citation] = {}
    for result, named in zip(shown, _named_in(shown, answer), strict=True):
        href = (
            preview_url(result.citation)
            if isinstance(result.citation, DocumentCitation)
            else None
        )
        label = clean_label(passage_label(result))
        previous = out.get((label, href))
        out[label, href] = Citation(
            label=label,
            href=href,
            named=named or (previous is not None and previous.named),
        )
    return tuple(out.values())
