# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Tests for the chat balance table (app.chat.balances)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from app.balances import format_amount, from_cents
from app.chat.balances import (
    OVERALL_LABEL,
    AccountBalance,
    BalanceTable,
    BalanceTotal,
    read_balance_table,
)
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


def _table_with_categories() -> BalanceTable:
    accounts = (
        _account("Main Checking", category="Cash"),
        _account("Example Retirement", category="Retirement"),
        _account("Harbor Brokerage", category="Investments"),
    )
    totals = (
        BalanceTotal(OVERALL_LABEL, Decimal(6), "2026-10-01"),
        BalanceTotal("Category Cash", Decimal(1), "2026-10-01", "Cash"),
        BalanceTotal("Category Investments", Decimal(2), "2026-10-01", "Investments"),
        BalanceTotal("Category Retirement", Decimal(3), "2026-10-01", "Retirement"),
    )
    return BalanceTable(accounts=accounts, totals=totals)


@pytest.mark.parametrize(
    ("question", "labels"),
    [
        ("How much cash do we have?", ["All cash accounts"]),
        ("What are our investments worth?", ["All investment accounts"]),
        (
            "What is the total in retirement and investment accounts?",
            ["All investment accounts", "All retirement accounts"],
        ),
        ("What is the total value?", ["All US dollar accounts"]),
        ("How much do we have?", ["All US dollar accounts"]),
        # A named account answers itself; no total is put above it.
        ("What is the balance of Main Checking?", []),
        # "Retirement" here is part of an account's name, not a category.
        ("What is the balance of Example Retirement?", []),
        # A category the portal has no total for gets none, never another one.
        ("How much do we hold in crypto?", []),
        ("What does the trust say about retirement?", []),
        ("What does the operating agreement say?", []),
    ],
)
def test_totals_shown_match_what_was_asked(question: str, labels: list[str]) -> None:
    """A question about one kind of money is not answered with all of it."""
    assert [t.label for t in _table_with_categories().totals_for(question)] == labels


def test_category_total_says_when_other_currencies_are_left_out() -> None:
    """A category with a euro account says its total is in US dollars."""
    table = BalanceTable(
        accounts=(_account("Euro Savings", category="Cash", currency="EUR"),),
        totals=(BalanceTotal("Category Cash", Decimal(1), "2026-10-01", "Cash"),),
    )
    found = table.totals_for("How much cash do we have?")
    assert [t.label for t in found] == ["All cash accounts in US dollars"]


def test_an_owner_name_is_not_read_as_a_category() -> None:
    """ "Investments" in a company's name does not ask for investment accounts."""
    table = BalanceTable(
        accounts=(_account("Operating", entity="Maple Investments LLC"),),
        totals=(
            BalanceTotal(OVERALL_LABEL, Decimal(1), "2026-10-01"),
            BalanceTotal(
                "Category Investments", Decimal(1), "2026-10-01", "Investments"
            ),
        ),
    )
    assert table.totals_for("What is Maple Investments LLC worth?") == ()


def _totals(*categories: str) -> tuple[BalanceTotal, ...]:
    overall = BalanceTotal(OVERALL_LABEL, Decimal(9), "2026-10-01")
    return (
        overall,
        *(
            BalanceTotal(f"Category {name}", Decimal(1), "2026-10-01", name)
            for name in categories
        ),
    )


@pytest.mark.parametrize(
    ("question", "labels", "also_listed"),
    [
        ("How much cash do we have?", ["All cash accounts"], ["Cash"]),
        ("What is our cash balance?", ["All cash accounts"], ["Cash"]),
        ("What is the total cash?", ["All cash accounts"], ["Cash"]),
        (
            "How much is in retirement, in total?",
            ["All retirement accounts"],
            ["Retirement"],
        ),
    ],
)
def test_an_account_called_like_a_kind_of_money_keeps_the_total(
    question: str, labels: list[str], also_listed: list[str]
) -> None:
    """An account called just "Cash" must not stand in for all the cash."""
    table = BalanceTable(
        accounts=(
            _account("Cash"),
            _account("Operating"),
            _account("Retirement", category="Retirement"),
        ),
        totals=_totals("Cash", "Retirement"),
    )
    assert [t.label for t in table.totals_for(question)] == labels
    assert [a.name for a in table.accounts_named_in(question)] == also_listed


ALL = OVERALL_LABEL
CASH = "All cash accounts"
CRYPTO = "All digital currency accounts"
INVESTED = "All investment accounts"
RETIRED = "All retirement accounts"


@pytest.mark.parametrize(
    ("question", "labels"),
    [
        # Counted in: the person asked about everything, so show everything too.
        ("How much are we worth, including crypto?", [ALL, CRYPTO]),
        ("What is our total balance including retirement?", [ALL, RETIRED]),
        ("How much do we have with our retirement accounts?", [ALL, RETIRED]),
        ("What is our total, plus crypto?", [ALL, CRYPTO]),
        ("How much are we worth, retirement included?", [ALL, RETIRED]),
        ("What is our total worth counting crypto?", [ALL, CRYPTO]),
        # Left out: no figure the portal holds is the one asked for.
        ("How much do we have, not counting retirement?", []),
        ("What is our total excluding crypto?", []),
        ("What is our total, not including our retirement accounts?", []),
        ("How much do we have without the retirement and investment accounts?", []),
        ("What are we worth apart from retirement?", []),
        ("How much do we have other than cash?", []),
        ("What is the total of our non-retirement accounts?", []),
        ("What is our total, retirement excluded?", []),
        # The kind that is asked for still gets its total.
        ("How much cash do we have, not counting retirement?", [CASH]),
        ("Excluding crypto, what are our investments worth?", [INVESTED]),
        ("Without counting crypto, what is our retirement total?", [RETIRED]),
        # Nothing the table holds is added or left out here.
        ("How much do we have, without the house?", [ALL]),
        ("How much cash do we have with the bank?", [CASH]),
    ],
)
def test_including_and_leaving_out_a_kind_of_money(
    question: str, labels: list[str]
) -> None:
    """ "including crypto" is not a question about crypto alone."""
    table = BalanceTable(
        accounts=(_account("Main Checking"),),
        totals=_totals("Cash", "Digital currency", "Investments", "Retirement"),
    )
    assert [t.label for t in table.totals_for(question)] == labels


@pytest.mark.parametrize(
    ("owner", "question", "labels"),
    [
        ("Maple Investments LLC", "What is Maple Investments worth?", []),
        ("Maple Investments, L.L.C.", "What is Maple Investments worth?", []),
        ("Oak Retirement Family Trust", "Oak Retirement Family's balance?", []),
        # Cut short, this name is only a kind of money, so it is still read as one.
        ("Retirement Trust", "How much is in retirement?", [RETIRED]),
        ("Maple Investments LLC", "What are our investments worth?", [INVESTED]),
    ],
)
def test_an_owner_named_without_its_ending_is_not_read_as_a_category(
    owner: str, question: str, labels: list[str]
) -> None:
    """People leave "LLC" and "Trust" off a company's name."""
    table = BalanceTable(
        accounts=(_account("Operating", entity=owner),),
        totals=_totals("Investments", "Retirement"),
    )
    assert [t.label for t in table.totals_for(question)] == labels


def _family() -> BalanceTable:
    accounts = (
        _account("Checking", entity="Maple Holdings LLC"),
        _account("Family Checking", entity="Example Family Trust"),
        _account("Savings", entity="Jane Example"),
        _account("Harbor Brokerage", entity="Jane Example", category="Investments"),
        _account("John IRA", entity="John Example", category="Retirement"),
        _account("Retirement Savings", entity="John Example", category="Retirement"),
    )
    return BalanceTable(
        accounts=accounts,
        totals=_totals("Cash", "Digital currency", "Investments", "Retirement"),
    )


@pytest.mark.parametrize(
    "question",
    [
        "How much cash does Maple Holdings have?",
        "How much is John's retirement worth?",
        "How much is John\u2019s retirement worth?",
        "How much does Jane have?",
        "What is Maple worth?",
        "How much do we have, not counting Maple Holdings?",
        "What is the Example Family Trust worth?",
    ],
)
def test_a_question_about_one_owner_gets_no_total_of_everyone(question: str) -> None:
    """The portal's totals cover every owner, so none of them answers this."""
    table = _family()
    assert table.totals_for(question) == ()
    assert table.owner_total_asked(question)


@pytest.mark.parametrize(
    "question",
    [
        "How much do we have?",
        "What is our family worth?",
        "How much will we have in cash?",
        "How much is in Family Checking?",
        "What does Jane's will say?",
    ],
)
def test_an_ordinary_question_does_not_name_an_owner(question: str) -> None:
    """Family words and account names are not mentions of an owner."""
    assert not _family().owner_total_asked(question)


@pytest.mark.parametrize(
    "question",
    [
        "How much do we have, not counting the money in our retirement accounts?",
        "How much do we have, not counting what's in retirement?",
        "What is our total excluding our own retirement accounts?",
        "How much do we have that isn't in retirement?",
        "How much are we worth if you don't include retirement?",
        "What is our total, but not retirement?",
        "What are we worth if we leave out retirement?",
        "What is our total? Do not count the retirement accounts.",
        "What is our total except for the money in crypto?",
        "How much of our money, that's not crypto, do we have in total?",
    ],
)
def test_a_left_out_kind_is_never_the_figure_shown(question: str) -> None:
    """Any wording that takes a kind of money out gets no figure for that kind."""
    assert _family().totals_for(question) == ()


def test_money_left_over_is_not_money_left_out() -> None:
    """ "Left" alone takes nothing away."""
    found = _family().totals_for("How much cash do we have left?")
    assert [t.label for t in found] == [CASH]


@pytest.mark.parametrize(
    ("question", "labels"),
    [
        ("What is our total balance, savings and all?", [ALL]),
        ("How much do we have altogether, savings included?", [ALL]),
        ("What is our total worth, counting the Harbor Brokerage?", [ALL]),
        ("How much do we have altogether, including checking?", [ALL]),
        ("How much retirement savings do we have?", [RETIRED]),
        ("What is the balance of Savings?", []),
        ("What is our total worth, not counting the Harbor Brokerage?", []),
    ],
)
def test_asking_for_everything_keeps_the_total_beside_an_account(
    question: str, labels: list[str]
) -> None:
    """An account named on the way to asking for a total does not replace it."""
    assert [t.label for t in _family().totals_for(question)] == labels


@pytest.mark.parametrize(
    ("question", "names"),
    [
        ("How much is in John's IRA?", ["John IRA"]),
        ("How much is in John\u2019s IRA?", ["John IRA"]),
    ],
)
def test_a_possessive_still_names_the_account(question: str, names: list[str]) -> None:
    """ "John's IRA" is the account called "John IRA"."""
    table = _family()
    assert [a.name for a in table.accounts_named_in(question)] == names
    assert table.totals_for(question) == ()


@pytest.mark.parametrize(
    ("question", "label"),
    [
        ("How much money is in our bank accounts?", "All cash accounts"),
        ("How much is in the bank?", "All cash accounts"),
        ("How much is in our IRAs?", "All retirement accounts"),
        ("How much is in our 401(k)?", "All retirement accounts"),
        ("What are our pensions worth?", "All retirement accounts"),
        ("How much bitcoin do we have?", "All digital currency accounts"),
    ],
)
def test_everyday_words_for_a_kind_of_money(question: str, label: str) -> None:
    """The bank means cash and an IRA means retirement."""
    assert [t.label for t in _family().totals_for(question)] == [label]


def test_checking_means_cash_when_no_account_is_called_that() -> None:
    """An account literally called "Checking" answers for itself instead."""
    found = _table_with_categories().totals_for("How much do we have in checking?")
    assert [t.label for t in found] == ["All cash accounts"]
