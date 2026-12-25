# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The balance table that chat sends to the model and shows to the user.

Figures come only from the portal's own tables: ``account_balances`` for one
row per account, and ``balances_daily`` for the daily totals. The same
``BalanceTable`` is written into the prompt and used to render any balance
shown next to an answer, so a figure on screen never comes from model text.

Totals are USD only, like the rest of the portal; accounts in other
currencies are listed with their currency and left out of totals, which is
why the overall total is labelled "All US dollar accounts".

Totals come from the latest day in ``balances_daily``, the same daily series
the finances page charts, while Home sums ``account_balances``. The two agree
when the daily snapshot is current; when a snapshot lags, the as-of date on
each figure shows which one is older. ADR-009 records the choice.

#CRITICAL: financial: amounts are integer cents from the database turned into
``Decimal`` dollars; no float arithmetic. #VERIFY:
tests/unit/test_chat_balances.py checks cents to dollars and the totals.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from app.balances import from_cents
from app.db import get_connection

if TYPE_CHECKING:
    from collections.abc import Iterable

    import aiosqlite

USD = "USD"
OVERALL_LABEL = "All US dollar accounts"
_WORD = re.compile(r"[a-z0-9]+")
# A simple keyword match, not an intent check (ADR-009).
_BALANCE_WORDS = re.compile(
    r"\b(balances?|totals?|worth|how much|value|cash)\b", re.IGNORECASE
)
# The words a question uses for each kind of money.
_ALTERNATIVES = r"alternatives?(?: investments?)?"
_CASH = r"cash"
_INVESTMENTS = r"investments?|invested"
_RETIREMENT = r"retirement"
_DIGITAL = r"digital currenc(?:y|ies)|crypto(?:currency|currencies)?"
# For each intake category: what the page calls its total, and the words in a
# question that ask for it. Alternatives comes first and takes its words out,
# so "alternative investments" does not also ask for Investments.
_CATEGORY_ASKED: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "Alternatives",
        "Alternative investment accounts",
        re.compile(rf"\b(?:{_ALTERNATIVES})\b"),
    ),
    ("Cash", "Cash accounts", re.compile(rf"\b(?:{_CASH})\b")),
    ("Investments", "Investment accounts", re.compile(rf"\b(?:{_INVESTMENTS})\b")),
    ("Retirement", "Retirement accounts", re.compile(rf"\b(?:{_RETIREMENT})\b")),
    (
        "Digital currency",
        "Digital currency accounts",
        re.compile(rf"\b(?:{_DIGITAL})\b"),
    ),
)
# One or more kinds in a row: "cash", "our retirement and investment accounts".
_KIND = (
    r"(?:(?:the|our|my|any|all|of|counting|including) )*"
    rf"(?:{_ALTERNATIVES}|{_CASH}|{_INVESTMENTS}|{_RETIREMENT}|{_DIGITAL})\b"
    r"(?: (?:accounts?|money|funds?))?"
)
_KINDS = rf"{_KIND}(?: (?:and|or|nor) {_KIND})*"
# "Not counting retirement" must not be answered with the retirement total, and
# "including crypto" asks about more than crypto. Phrases that leave a kind out
# are taken out first, so "not including" is never read as "including".
_LEFT_OUT = re.compile(
    r"\b(?:not counting|not including|not in|excluding|except(?: for)?|without|"
    r"with no|besides|other than|apart from|aside from|outside(?: of)?|"
    rf"leaving out|minus|non) {_KINDS}"
    rf"|\b{_KINDS} (?:excluded|not included|not counted|left out)\b"
)
_ADDED_IN = re.compile(
    rf"\b(?:including|with|plus|as well as|counting) {_KINDS}"
    rf"|\b{_KINDS} (?:included|counted)\b"
)
# Endings of a company or trust name that people leave off when they say it.
_OWNER_ENDING = re.compile(
    r"(?: (?:l ?l ?c|l ?l ?p|l ?p|ltd|limited|inc|incorporated|co|corp|"
    r"corporation|company|partnership|trust))+$"
)


@dataclass(frozen=True)
class AccountBalance:
    """One account's latest balance.

    Attributes:
        name (str): Account name shown to the user.
        category (str): Account category.
        entity (str | None): Owning entity's name, when known.
        amount (Decimal): Balance in the account's currency.
        currency (str): ISO currency code.
        as_of (str): ISO date the balance is as of.
    """

    name: str
    category: str
    entity: str | None
    amount: Decimal
    currency: str
    as_of: str


@dataclass(frozen=True)
class BalanceTotal:
    """One total the table lists.

    Attributes:
        label (str): What the total covers, for example "All US dollar accounts".
        amount (Decimal): Total in US dollars.
        as_of (str): Date of the oldest value counted in the total.
        category (str | None): The category it adds up; None for the overall
            total.
    """

    label: str
    amount: Decimal
    as_of: str
    category: str | None = None


@dataclass(frozen=True)
class BalanceTable:
    """Every balance and total chat may state.

    Attributes:
        accounts (tuple[AccountBalance, ...]): One row per account.
        totals (tuple[BalanceTotal, ...]): Totals, overall first.
    """

    accounts: tuple[AccountBalance, ...]
    totals: tuple[BalanceTotal, ...]

    def is_empty(self) -> bool:
        """Say whether the table has no rows at all.

        Returns:
            bool: True when there are no accounts and no totals.
        """
        return not self.accounts and not self.totals

    def overall_total(self) -> BalanceTotal | None:
        """Return the all-accounts total, when there is one.

        Returns:
            BalanceTotal | None: The overall total, or None.
        """
        return self.totals[0] if self.totals else None

    def totals_for(self, question: str) -> tuple[BalanceTotal, ...]:
        """Return the totals that answer a balance question.

        A question that names a kind of account ("cash", "retirement") gets
        that category's total, or nothing when there is none, never a
        different total. "Including crypto" adds the overall total to it.
        "Not counting retirement" gets no retirement total, and no overall
        total either, because that one counts retirement. A question that
        names an account gets no total. Any other balance question gets the
        overall total.

        Args:
            question (str): The question as asked.

        Returns:
            tuple[BalanceTotal, ...]: Totals to show, possibly none.
        """
        if not _BALANCE_WORDS.search(question):
            return ()
        text, left_out = _LEFT_OUT.subn("|", self._without_names(question))
        asked = _categories_in(text)
        overall = self.overall_total()
        if not asked:
            if left_out or overall is None or self.accounts_named_in(question):
                return ()
            return (overall,)
        found = tuple(
            replace(total, label=self._category_label(total.category, asked))
            for total in self.totals
            if total.category is not None and total.category in asked
        )
        if overall is not None and _ADDED_IN.search(text):
            return (overall, *found)
        return found

    def _without_names(self, question: str) -> str:
        # An account or owner name such as "Maple Investments LLC" is not a
        # request for that category, so names are taken out. A name that is
        # nothing but a kind of money ("Cash") stays: taking it out would
        # answer "how much cash" with that one account.
        text = word_run(question)
        owners = [word_run(a.entity).strip() for a in self.accounts if a.entity]
        names = [word_run(a.name).strip() for a in self.accounts]
        names += owners + [_OWNER_ENDING.sub("", owner) for owner in owners]
        for name in sorted(names, key=len, reverse=True):
            if name and not any(w.fullmatch(name) for _, _, w in _CATEGORY_ASKED):
                text = text.replace(f" {name} ", " | ")
        return text

    def _category_label(self, category: str, asked: dict[str, str]) -> str:
        label = asked[category]
        left_out = any(
            a.category == category and a.currency != USD for a in self.accounts
        )
        return f"{label} in US dollars" if left_out else label

    def accounts_named_in(self, *texts: str) -> tuple[AccountBalance, ...]:
        """Return the accounts whose full name appears in any of the texts.

        Matching ignores case and punctuation and needs the whole name as a
        run of words. When both "Brokerage" and "Brokerage Two" exist, a text
        that says "Brokerage Two" matches only the longer name; a text that
        says "Brokerage" alone still matches the shorter one. Every account
        with a matched name is returned, because two owners can each have a
        "Checking" account and showing one would give the other's figure.

        Args:
            *texts (str): Question and answer text to look in.

        Returns:
            tuple[AccountBalance, ...]: Matching accounts, in table order.
        """
        keys = [word_run(account.name).strip() for account in self.accounts]
        found = names_in(keys, *texts)
        pairs = zip(self.accounts, keys, strict=True)
        return tuple(account for account, key in pairs if key in found)


def _categories_in(text: str) -> dict[str, str]:
    asked: dict[str, str] = {}
    for category, label, words in _CATEGORY_ASKED:
        text, found = words.subn("|", text)
        if found:
            asked[category] = label
    return asked


def word_run(text: str) -> str:
    """Return the text as lowercase words joined by single spaces, padded.

    Args:
        text (str): Any text.

    Returns:
        str: For example ``" harbor brokerage "``.
    """
    found: list[str] = _WORD.findall(text.lower())
    return f" {' '.join(found)} "


def names_in(names: Iterable[str], *texts: str) -> set[str]:
    """Return the names that appear in any text as a whole run of words.

    Longer names are tried first and blanked out once found, so a shorter
    name inside a longer one does not count on the strength of it.

    Args:
        names (Iterable[str]): Names already in ``word_run`` form, unpadded.
        *texts (str): Text to look in.

    Returns:
        set[str]: The names found.
    """
    haystacks: list[str] = [word_run(text) for text in texts]
    found: set[str] = set()
    # dict.fromkeys keeps table order for names of equal length.
    for name in sorted(dict.fromkeys(names), key=len, reverse=True):
        needle = f" {name} "
        if not name or not any(needle in hay for hay in haystacks):
            continue
        found.add(name)
        haystacks = [hay.replace(needle, " | ") for hay in haystacks]
    return found


def _account(row: aiosqlite.Row) -> AccountBalance:
    entity = row["entity_name"]
    return AccountBalance(
        name=str(row["account_name"]),
        category=str(row["category"]),
        entity=str(entity) if entity else None,
        amount=from_cents(int(row["value_cents"])),
        currency=str(row["currency"]),
        as_of=str(row["as_of"]),
    )


async def _accounts(conn: aiosqlite.Connection) -> tuple[AccountBalance, ...]:
    cursor = await conn.execute(
        "SELECT b.account_name, b.category, b.value_cents, b.currency, b.as_of, "
        "e.name AS entity_name "
        "FROM account_balances AS b LEFT JOIN entities AS e ON e.id = b.entity_id "
        "ORDER BY b.category, b.account_name"
    )
    return tuple(_account(row) for row in await cursor.fetchall())


async def _daily_totals(conn: aiosqlite.Connection) -> tuple[BalanceTotal, ...]:
    """Return the totals for the latest day in ``balances_daily``.

    Args:
        conn (aiosqlite.Connection): Open connection.

    Returns:
        tuple[BalanceTotal, ...]: Overall total, then one per category; empty
        when the daily table has no USD rows.
    """
    cursor = await conn.execute(
        "SELECT MAX(date) AS day FROM balances_daily WHERE currency = ?", (USD,)
    )
    row = await cursor.fetchone()
    day = row["day"] if row is not None else None
    if not day:
        return ()
    cursor = await conn.execute(
        "SELECT category, SUM(value_cents) AS cents, MIN(as_of) AS oldest "
        "FROM balances_daily WHERE date = ? AND currency = ? "
        "GROUP BY category ORDER BY category",
        (day, USD),
    )
    rows = await cursor.fetchall()
    per_category = [
        BalanceTotal(
            label=f"Category {r['category']}",
            amount=from_cents(int(r["cents"])),
            as_of=str(r["oldest"]),
            category=str(r["category"]),
        )
        for r in rows
    ]
    overall = BalanceTotal(
        label=OVERALL_LABEL,
        amount=sum((t.amount for t in per_category), Decimal(0)),
        as_of=min(t.as_of for t in per_category),
    )
    return (overall, *per_category)


def _totals_from_accounts(
    accounts: tuple[AccountBalance, ...],
) -> tuple[BalanceTotal, ...]:
    usd = [a for a in accounts if a.currency == USD]
    if not usd:
        return ()
    categories = sorted({a.category for a in usd})
    per_category = [
        BalanceTotal(
            label=f"Category {name}",
            amount=sum((a.amount for a in usd if a.category == name), Decimal(0)),
            as_of=min(a.as_of for a in usd if a.category == name),
            category=name,
        )
        for name in categories
    ]
    overall = BalanceTotal(
        label=OVERALL_LABEL,
        amount=sum((a.amount for a in usd), Decimal(0)),
        as_of=min(a.as_of for a in usd),
    )
    return (overall, *per_category)


async def read_balance_table() -> BalanceTable:
    """Read the balance table from the portal's SQLite cache.

    Totals come from the latest day in ``balances_daily``; when that table
    has no USD rows yet, they are summed from the account rows instead.

    Returns:
        BalanceTable: Accounts and totals; empty when nothing is cached.
    """
    async with get_connection() as conn:
        accounts = await _accounts(conn)
        totals = await _daily_totals(conn)
    return BalanceTable(
        accounts=accounts, totals=totals or _totals_from_accounts(accounts)
    )
