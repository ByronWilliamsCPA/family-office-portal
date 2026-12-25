# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Tests for the chat balance table (app.chat.balances)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from decimal import Decimal
from typing import TYPE_CHECKING, get_args

import pytest

from app.balances import format_amount, from_cents
from app.chat.balances import (
    OVERALL_LABEL,
    AccountBalance,
    BalanceTable,
    BalanceTotal,
    read_balance_table,
)
from app.models import BALANCE_CATEGORIES
from tests.unit.chat_fakes import seed_balances

if TYPE_CHECKING:
    from pathlib import Path


def test_cents_become_exact_dollars() -> None:
    """Cents become dollars without float drift, with two decimal places."""
    assert from_cents(123456789) == Decimal("1234567.89")
    assert from_cents(-5) == Decimal("-0.05")
    assert str(from_cents(100)) == "1.00"


def test_format_amount() -> None:
    """USD shows a dollar sign; other currencies show their code."""
    assert format_amount(Decimal("1234567.891")) == "$1,234,567.89"
    assert format_amount(Decimal(-12)) == "-$12.00"
    assert format_amount(Decimal("100.5"), "EUR") == "100.50 EUR"


async def test_empty_cache_gives_empty_table(portal_env: dict[str, str]) -> None:
    """With nothing cached the table is empty."""
    del portal_env
    table = await read_balance_table()
    assert table.is_empty()
    assert table.overall_total() is None


async def test_reads_accounts_and_daily_totals(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """Accounts come with entity names; totals come from the latest day."""
    del portal_env
    seed_balances(tmp_db_path)
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        # An older day must not be counted.
        conn.execute(
            "INSERT INTO balances_daily (date, account_id, category, value_cents, "
            "as_of, currency) VALUES ('2026-09-01', 'acct-1', 'Investments', 1, "
            "'2026-09-01', 'USD')"
        )
        conn.commit()
    table = await read_balance_table()
    names = [(a.name, a.entity, a.amount, a.as_of) for a in table.accounts]
    assert names == [
        ("Main Checking", None, Decimal("2500.00"), "2026-10-01"),
        ("Harbor Brokerage", "Maple Holdings LLC", Decimal("1234567.89"), "2026-09-30"),
    ]
    totals = [(t.label, t.amount, t.as_of) for t in table.totals]
    assert totals == [
        ("All US dollar accounts", Decimal("1237067.89"), "2026-09-30"),
        ("Category Cash", Decimal("2500.00"), "2026-10-01"),
        ("Category Investments", Decimal("1234567.89"), "2026-09-30"),
    ]


async def test_totals_fall_back_to_accounts(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """Without daily rows, totals are summed from USD accounts only."""
    del portal_env
    seed_balances(tmp_db_path)
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        conn.execute("DELETE FROM balances_daily")
        conn.execute(
            "INSERT INTO account_balances (account_id, account_name, category, "
            "source, value_cents, as_of, fetched_at, currency) VALUES "
            "('acct-3', 'Euro Savings', 'Cash', 'manual', 999, '2026-08-01', "
            "'2026-10-01T00:00:00+00:00', 'EUR')"
        )
        conn.commit()
    table = await read_balance_table()
    assert len(table.accounts) == 3
    totals = [(t.label, t.amount, t.as_of) for t in table.totals]
    assert totals == [
        ("All US dollar accounts", Decimal("1237067.89"), "2026-09-30"),
        ("Category Cash", Decimal("2500.00"), "2026-10-01"),
        ("Category Investments", Decimal("1234567.89"), "2026-09-30"),
    ]


async def test_non_usd_only_has_no_totals(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """Accounts in other currencies alone give no totals."""
    del portal_env
    with closing(sqlite3.connect(tmp_db_path)) as conn:
        conn.execute(
            "INSERT INTO account_balances (account_id, account_name, category, "
            "source, value_cents, as_of, fetched_at, currency) VALUES "
            "('acct-3', 'Euro Savings', 'Cash', 'manual', 999, '2026-08-01', "
            "'2026-10-01T00:00:00+00:00', 'EUR')"
        )
        conn.commit()
    table = await read_balance_table()
    assert table.totals == ()
    assert not table.is_empty()


def _account(
    name: str,
    *,
    entity: str | None = None,
    category: str = "Cash",
    currency: str = "USD",
) -> AccountBalance:
    return AccountBalance(
        name=name,
        category=category,
        entity=entity,
        amount=Decimal(1),
        currency=currency,
        as_of="2026-10-01",
    )


def test_accounts_named_in_matches_whole_names() -> None:
    """Names match case-insensitively as whole word runs."""
    table = BalanceTable(
        accounts=(_account("Brokerage"), _account("Brokerage Two"), _account("Main")),
        totals=(),
    )
    found = table.accounts_named_in("What is in brokerage two?", "")
    assert [a.name for a in found] == ["Brokerage Two"]
    found = table.accounts_named_in("x", "The Brokerage, as of today.")
    assert [a.name for a in found] == ["Brokerage"]
    assert table.accounts_named_in("Mainly nothing") == ()


def test_accounts_that_share_a_name_are_all_returned() -> None:
    """A name two owners use lists both, or the figure shown could be wrong."""
    table = BalanceTable(
        accounts=(
            _account("Checking", entity="Maple Holdings LLC"),
            _account("checking", entity="Oak Family Trust"),
            _account("Savings"),
        ),
        totals=(),
    )
    found = table.accounts_named_in("How much is in Checking?")
    assert [a.entity for a in found] == ["Maple Holdings LLC", "Oak Family Trust"]


_EVERY_TOTAL = [
    "All US dollar accounts",
    "All cash accounts",
    "All investment accounts",
    "All retirement accounts",
    "All alternative investment accounts",
    "All digital currency accounts",
]


def _every_category() -> BalanceTable:
    categories = sorted(get_args(BALANCE_CATEGORIES))
    accounts = (
        _account("Checking", entity="Maple Holdings LLC"),
        _account("John IRA", entity="John Example", category="Retirement"),
    )
    totals = (
        BalanceTotal(OVERALL_LABEL, Decimal(5), "2026-10-01"),
        *(
            BalanceTotal(f"Category {name}", Decimal(1), "2026-10-01", name)
            for name in categories
        ),
    )
    return BalanceTable(accounts=accounts, totals=totals)


@pytest.mark.parametrize(
    "question",
    [
        "How much money do we have?",
        "How much cash do we have?",
        "What is our total if you leave out retirement?",
        "How much does Maple Holdings have?",
        "What is John's IRA worth?",
        "I can't find my statement. What is our balance?",
    ],
)
def test_every_balance_question_gets_every_total(question: str) -> None:
    """No wording picks one figure, so none can pick the wrong one."""
    found = _every_category().totals_for(question)
    assert [t.label for t in found] == _EVERY_TOTAL


def test_a_category_without_a_name_on_the_page_cannot_slip_in() -> None:
    """Each intake category is listed; a new one must be given a label."""
    listed = _every_category().totals_for("What is our total?")
    assert {t.category for t in listed[1:]} == set(get_args(BALANCE_CATEGORIES))


def test_a_question_about_something_else_gets_no_total() -> None:
    """Only a balance word brings the figures up."""
    table = _every_category()
    assert table.totals_for("What does the operating agreement say?") == ()
    assert table.totals_for("What does the trust say about retirement?") == ()


def test_category_total_says_when_other_currencies_are_left_out() -> None:
    """A category with a euro account says its total is in US dollars."""
    table = BalanceTable(
        accounts=(_account("Euro Savings", category="Cash", currency="EUR"),),
        totals=(
            BalanceTotal(OVERALL_LABEL, Decimal(1), "2026-10-01"),
            BalanceTotal("Category Cash", Decimal(1), "2026-10-01", "Cash"),
        ),
    )
    found = table.totals_for("How much cash do we have?")
    assert [t.label for t in found] == [
        OVERALL_LABEL,
        "All cash accounts in US dollars",
    ]


@pytest.mark.parametrize("apostrophe", ["'", "\u2019"])
def test_a_possessive_still_names_the_account(apostrophe: str) -> None:
    """ "John's IRA" is the account called "John IRA"."""
    found = _every_category().accounts_named_in(
        f"How much is in John{apostrophe}s IRA?"
    )
    assert [a.name for a in found] == ["John IRA"]
