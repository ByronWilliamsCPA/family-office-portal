# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The entity type shown to people is plain English (local-run finding M4)."""

from __future__ import annotations

import pytest

from app.templating import entity_type_label


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("llc", "LLC"),
        ("s_corporation", "S corporation"),
        ("corporation", "Corporation"),
        ("sole_proprietorship", "Sole proprietorship"),
        ("non_profit", "Non-profit"),
        ("trust", "Trust"),
        ("household", "Household"),
        ("some_new_type", "Some new type"),
        ("  Trust ", "Trust"),
    ],
)
def test_known_and_unknown_types_read_as_words(raw: str, shown: str) -> None:
    """Underscores never reach the page, and acronyms keep their capitals."""
    assert entity_type_label(raw) == shown


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_empty_type_shows_nothing(raw: str | None) -> None:
    """A missing type gives an empty string rather than an error."""
    assert entity_type_label(raw) == ""
