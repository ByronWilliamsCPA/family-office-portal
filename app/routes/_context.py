# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Helpers shared by page routes for building template context."""

from __future__ import annotations

import json
from datetime import date
from itertools import pairwise
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app import cache
from app.balances import from_cents
from app.chat.service import chat_panel_state
from app.config import local_today
from app.db import get_connection
from app.entity_status import State, entity_view, is_closed
from app.models import MANUAL_MARK_SOURCE

if TYPE_CHECKING:
    from starlette.requests import Request


def is_admin(request: Request) -> bool:
    """Return True when the signed-in user has the Admin role.

    Args:
        request (Request): Current request.

    Returns:
        bool: True for Admin, False otherwise.
    """
    principal = getattr(request.state, "principal", None)
    return bool(principal is not None and principal.is_admin)


def include_confidential(request: Request) -> bool:
    """Return True when the signed-in user may see confidential documents.

    Only an Admin may; this names the document rule at its call sites.

    Args:
        request (Request): Current request.

    Returns:
        bool: True for Admin, False otherwise.
    """
    return is_admin(request)


async def freshness(dataset: str) -> dict[str, Any]:
    """Return the last-updated time and stale flag for one dataset.

    The freshness time is read once and the stale flag is computed from it.

    Args:
        dataset (str): Dataset name from ``cache.DATASET_TABLES``.

    Returns:
        dict[str, Any]: ``updated`` and ``stale`` template values.
    """
    updated = await cache.last_fetched_at(dataset)
    stale = cache.is_older_than(updated, cache.STALENESS_HOURS[dataset])
    return {"updated": updated, "stale": stale}


# Values older than this many days are flagged even when the portal fetched
# them recently: manual marks are monthly, so a mark older than about five
# weeks means one was missed.
# #ASSUME: financial: 35 days suits monthly marks and weekly Xero
# reconciliation. #VERIFY with the admin once real sources are connected.
AS_OF_WARN_DAYS = 35


def as_of_is_stale(oldest: str | None) -> bool:
    """Return True when the oldest as-of date is past ``AS_OF_WARN_DAYS``.

    Args:
        oldest (str | None): Oldest as-of date as ``YYYY-MM-DD``, or None.

    Returns:
        bool: False when there is no date.
    """
    if oldest is None:
        return False
    return (local_today() - date.fromisoformat(oldest)).days > AS_OF_WARN_DAYS


async def balances_summary() -> dict[str, Any]:
    """Return the current USD account total with its fetch and as-of freshness.

    Only USD rows are summed (the balance feed is USD-only for now); other
    currencies are counted so the page can say they are left out.

    Freshness is judged per provider: one provider that stopped reporting makes
    the section show the existing out-of-date label even when others are new.

    Returns:
        dict[str, Any]: ``total_value`` (Decimal dollars, or None when no USD
        balances are cached), ``balances_updated``, ``balances_stale``,
        ``oldest_as_of`` (date text or None), ``as_of_stale`` (bool), and
        ``excluded_currency_count``.
    """
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT "
            "SUM(CASE WHEN currency = 'USD' THEN 1 ELSE 0 END) AS n, "
            "SUM(CASE WHEN currency = 'USD' THEN value_cents ELSE 0 END) AS cents, "
            "MIN(CASE WHEN currency = 'USD' THEN as_of END) AS oldest, "
            "SUM(CASE WHEN currency = 'USD' THEN 0 ELSE 1 END) AS other "
            "FROM account_balances"
        )
        row = await cursor.fetchone()
    count = int(row["n"] or 0) if row is not None else 0
    total = None if row is None or count == 0 else from_cents(int(row["cents"]))
    oldest = str(row["oldest"]) if row is not None and row["oldest"] else None
    state = await freshness("balances")
    return {
        "total_value": total,
        "balances_updated": state["updated"],
        "balances_stale": state["stale"],
        "oldest_as_of": oldest,
        "as_of_stale": as_of_is_stale(oldest),
        "excluded_currency_count": int(row["other"] or 0) if row is not None else 0,
    }


async def portfolio_accounts() -> dict[str, Any]:
    """Return the Portfolio account list with freshness of just those accounts.

    Freshness follows the same per-provider rule as Finances (the oldest
    delivery decides, so one provider that stopped reporting marks the list
    out of date while its last values stay), but it is computed only over the
    accounts the list shows (USD, Portfolio categories). A stopped cash feed
    or an old non-USD row therefore cannot flag a list it does not feed. The
    as-of note covers the same accounts.

    Returns:
        dict[str, Any]: ``accounts`` (``cache.PortfolioAccount`` list, largest
        first), ``balances_updated`` (oldest delivery among them, or None when there are
        none or one time is unreadable),
        ``balances_stale``, ``oldest_as_of`` (date text or None),
        ``as_of_stale`` (bool), ``excluded_currency_count`` (non-USD accounts
        in the Portfolio categories) and ``balances_delivered`` (True when any
        balance row exists, so an empty list can say nothing is reported
        rather than that an update is coming).
    """
    # Read "was anything delivered" first: a delivery landing between the
    # reads can then only add accounts to a list that already says so, never
    # show "none reported" beside accounts that just arrived.
    delivered = await cache.has_balances()
    accounts = await cache.get_portfolio_accounts()
    times = [a.fetched_at for a in accounts]
    # One unreadable time makes the whole list read as "not updated yet".
    updated = None if None in times else min((t for t in times if t), default=None)
    oldest = min((a.as_of for a in accounts), default=None)
    return {
        "accounts": accounts,
        "balances_updated": updated,
        "balances_stale": cache.is_older_than(
            updated, cache.STALENESS_HOURS["balances"]
        ),
        "oldest_as_of": oldest,
        "as_of_stale": as_of_is_stale(oldest),
        "excluded_currency_count": await cache.count_non_usd_portfolio_accounts(),
        "balances_delivered": delivered,
    }


# Plain-English names for balance feeds; anything else is shown from its name.
SOURCE_LABELS: MappingProxyType[str, str] = MappingProxyType(
    {
        "broker_report": "Brokerage report",
        MANUAL_MARK_SOURCE: "Manual entry from a statement",
        "xero_bank": "Bank accounts",
        "crypto_tracker": "Digital currency tracker",
    }
)

# Entity types listed under "person and household"; every other known type is
# listed under "company and trust", and accounts with no cached owner get a
# heading of their own.
# #ASSUME: external resource: the entities backend (llc-manager) reports
# people and households with the types ``individual`` and ``household``. The
# llc-manager entity model has both (merged in its PR #105; checked in its
# ``models/entity.py`` and the seed on 2026-12-12), next to llc,
# corporation, s_corporation, partnership, sole_proprietorship, trust,
# non_profit and other.
# #VERIFY: if llc-manager renames either type, update these two values; they
# are compared lowercased, and a renamed person would be listed under
# "company and trust".
PEOPLE_KINDS = frozenset({"individual", "household"})

# A line needs two points; one day of history is a table row only.
_MIN_CHART_POINTS = 2


def is_person(row: Any) -> bool:  # noqa: ANN401  # sqlite3.Row or mapping
    """Return True for a person or a household: an owner, not an entity.

    Args:
        row (Any): Entity row or view with a ``type`` column.

    Returns:
        bool: True when the type is one of ``PEOPLE_KINDS``.
    """
    return str(row["type"] or "").strip().lower() in PEOPLE_KINDS


def source_label(source: str) -> str:
    """Return a plain-English name for a balance feed.

    Args:
        source (str): Feed name such as ``manual_mark``.

    Returns:
        str: The friendly label for a known feed. For an unknown feed, the
        name with underscores turned into spaces and its first letter
        capitalized.
    """
    known = SOURCE_LABELS.get(source)
    if known is not None:
        return known
    text = source.replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def _trend_json(points: list[cache.TrendPoint]) -> str:
    """Encode the trend for the chart script as exact decimal strings.

    Args:
        points (list[cache.TrendPoint]): Daily totals, oldest first.

    Returns:
        str: JSON array of ``{"date", "total"}`` objects.
    """
    return json.dumps(
        [{"date": p.date, "total": str(p.total)} for p in points],
        separators=(",", ":"),
    )


async def _account_list_changes(points: list[cache.TrendPoint]) -> list[str]:
    """Return the trend days whose accounts differ from the recorded day before.

    A provider connected part way through, or an account closed, moves the
    total by its whole balance. The page says so instead of restating history.

    #ASSUME: financial: two days cover the same money when they hold the same
    USD account ids; an account that comes back under a new id reads as a
    change, which is the cautious reading.
    #VERIFY: with the first real delivery from each provider, confirm that
    account ids stay the same from one day to the next.

    Args:
        points (list[cache.TrendPoint]): The trend as shown, oldest first.

    Returns:
        list[str]: Days of change, ``YYYY-MM-DD``, oldest first.
    """
    if not points:
        return []
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT date, account_id FROM balances_daily "
            "WHERE currency = 'USD' AND date >= ? AND date <= ?",
            (points[0].date, points[-1].date),
        )
        rows = await cursor.fetchall()
    accounts: dict[str, set[str]] = {}
    for row in rows:
        accounts.setdefault(str(row["date"]), set()).add(str(row["account_id"]))
    return [
        later
        for earlier, later in pairwise(sorted(accounts))
        if accounts[earlier] != accounts[later]
    ]


async def balance_breakdown() -> dict[str, Any]:
    """Return template values for the category, entity, trend and source blocks.

    Both Viewers and Admins see every value returned here: the per-owner
    totals and cash account names are the family's own figures, which both
    roles may read (only document confidentiality and the admin pages are
    limited to Admin).

    Returns:
        dict[str, Any]: ``categories``, ``people``, ``companies``,
        ``unknown_owners``, ``trend_rows`` (newest first), ``trend_json``
        (oldest first), ``trend_chart`` (True when at least two days exist),
        ``trend_days``, ``trend_changes`` (days the list of accounts changed),
        ``sources_list`` and ``cash_accounts``.
    """
    entities = await cache.get_balance_totals_by_entity()
    trend = await cache.get_daily_totals()
    sources = [
        {
            "label": source_label(src.source),
            "accounts": src.accounts,
            "oldest": src.oldest_as_of,
            "newest": src.newest_as_of,
        }
        for src in await cache.get_balance_sources()
    ]
    return {
        "categories": await cache.get_balance_totals_by_category(),
        "people": [e for e in entities if e.known and e.kind in PEOPLE_KINDS],
        "companies": [e for e in entities if e.known and e.kind not in PEOPLE_KINDS],
        "unknown_owners": [e for e in entities if not e.known],
        "trend_rows": list(reversed(trend)),
        "trend_json": _trend_json(trend),
        "trend_chart": len(trend) >= _MIN_CHART_POINTS,
        "trend_days": cache.TREND_DAYS,
        "trend_changes": await _account_list_changes(trend),
        "sources_list": sources,
        "cash_accounts": await cache.get_cash_accounts(),
    }


_UPCOMING_LIMIT = 5
_RECENT_LIMIT = 5

# Listed under Coming up even without a date: something is waiting.
_NEEDS_ATTENTION = frozenset({State.OVERDUE, State.DUE_SOON})


def _state(view: dict[str, Any]) -> State | None:
    """Return the state of an entity view's status label, if it has one."""
    label = view["status_label"]
    return None if label is None else label.state


def _urgency(view: dict[str, Any]) -> tuple[int, str]:
    """Sort key: overdue, then due soon with no date, then everything by date.

    An empty date sorts before any date, so an overdue entity with no date
    leads the list instead of falling off the end of it.
    """
    next_date = str(view["next_date"] or "")
    state = _state(view)
    if state is State.OVERDUE:
        return (0, next_date)
    if state is State.DUE_SOON and not next_date:
        return (1, next_date)
    return (2, next_date)


def _is_waiting(view: dict[str, Any]) -> bool:
    """Return True when an entity view has a date or a status asking for action.

    A closed entity that owes nothing reads as inactive, and its old date is
    not something coming up.
    """
    state = _state(view)
    if state is State.INACTIVE:
        return False
    return bool(view["next_date"]) or state in _NEEDS_ATTENTION


# #ASSUME: external resource: llc-manager reports "current" only when nothing
# is due within its 60 day window, so "current" on every open entity is the one
# ground for telling the family that nothing is due.
# #VERIFY: confirm against llc-manager's compliance service before this is
# relied on (see ``app.entity_status``).
def coming_up(
    views: list[dict[str, Any]], *, stale: bool
) -> tuple[list[dict[str, Any]], bool]:
    """Pick the Coming up entries and say whether nothing is due soon.

    People are never listed, but one with something waiting still counts: the
    page must not say nothing is due while their own page says otherwise.

    Args:
        views (list[dict[str, Any]]): Every entity view, people included.
        stale (bool): True when the entity data is older than its threshold.

    Returns:
        tuple[list[dict[str, Any]], bool]: The entities with a date, or overdue
        or due soon without one, most urgent first; and True only when the
        data is fresh, every open entity reports current, and so does
        everyone and everything with something waiting.
    """
    waiting = [v for v in views if _is_waiting(v)]
    listed = sorted((v for v in waiting if not is_person(v)), key=_urgency)
    open_views = [v for v in views if not is_person(v) and not is_closed(v)]
    nothing_due = (
        not stale
        and bool(open_views)
        and all(_state(v) is State.CURRENT for v in (*open_views, *waiting))
    )
    return listed, nothing_due


async def list_freshness() -> dict[str, Any]:
    """Return how old the entity and document lists are, for pages with both.

    Call this before reading the rows: a refresh landing between the two reads
    can then only make new rows look old, never old rows look new.

    Returns:
        dict[str, Any]: ``entities_updated``, ``entities_stale``,
        ``documents_updated`` and ``documents_stale``.
    """
    values: dict[str, Any] = {}
    for dataset in ("entities", "documents"):
        state = await freshness(dataset)
        values[f"{dataset}_updated"] = state["updated"]
        values[f"{dataset}_stale"] = state["stale"]
    return values


async def home_context(request: Request) -> dict[str, Any]:
    """Build the Home page context: balances, dates, documents and chat state.

    Args:
        request (Request): Current request.

    Returns:
        dict[str, Any]: Template values for ``pages/home.html``.
    """
    lists = await list_freshness()
    views = [entity_view(row) for row in await cache.get_entities()]
    upcoming, nothing_due = coming_up(views, stale=lists["entities_stale"])
    admin = include_confidential(request)
    documents = await cache.get_documents(include_confidential=admin)
    recent = sorted(documents, key=lambda d: str(d["added_at"] or ""), reverse=True)[
        :_RECENT_LIMIT
    ]
    return {
        "upcoming": upcoming[:_UPCOMING_LIMIT],
        "more_upcoming": len(upcoming[_UPCOMING_LIMIT:]),
        "nothing_due": nothing_due,
        # Includes dates that Coming up does not list, so the page never says
        # there are none while a person's or closed entity's page shows one.
        "dates_on_file": any(
            v["next_date"] or _state(v) in _NEEDS_ATTENTION for v in views
        ),
        **lists,
        "recent_documents": recent,
        "chat": await chat_panel_state(is_admin=is_admin(request)),
        **(await balances_summary()),
        **(await balance_breakdown()),
    }
