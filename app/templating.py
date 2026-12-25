# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Jinja2 environment, filters, and the shared page-render helper."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi.templating import Jinja2Templates

from app.balances import format_amount
from app.config import BACKENDS, display_zone, load_settings
from app.document_files import document_url
from app.entity_status import clean_date
from app.retrieval.settings import document_search_connected

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

_NOT_AVAILABLE = "Not available"

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("home", "Home", "/"),
    ("documents", "Documents", "/documents"),
    ("finances", "Finances", "/finances"),
    ("portfolio", "Portfolio", "/portfolio"),
    ("entities", "Entities", "/entities"),
)


def friendly_time(value: datetime | str | None) -> str:
    """Format a timestamp for primary users, for example "Sep 28, 2026, 3:05 PM".

    Args:
        value (datetime | str | None): Timestamp or ISO 8601 text.

    Returns:
        str: Plain-English timestamp, or "not yet" when missing.
    """
    if value is None or value == "":
        return "not yet"
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    local = parsed.astimezone(display_zone())
    hour = local.strftime("%I").lstrip("0") or "12"
    clock = f"{hour}:{local.strftime('%M %p')}"
    return f"{local.strftime('%b')} {local.day}, {local.year}, {clock}"


def friendly_date(value: str | None) -> str:
    """Format an ISO date as "December 1, 2026".

    Args:
        value (str | None): ISO date text.

    Returns:
        str: Plain-English date, or an empty string when missing or not a
        date. A document date is stored as the backend sent it, so one bad
        value must not take down the page that lists it.
    """
    cleaned = clean_date(value)
    if cleaned is None:
        return ""
    parsed = datetime.fromisoformat(cleaned)
    return f"{parsed.strftime('%B')} {parsed.day}, {parsed.year}"


def money(value: Decimal | float | str | None) -> str:
    """Format a dollar amount with no cents, for example "$1,250,000".

    Args:
        value (Decimal | float | str | None): Amount in dollars. SQLite keeps
            text it cannot read as a number, so a cached amount can be text.

    Returns:
        str: Formatted amount, or "Not available" when missing or not a
        finite number.
    """
    if value is None:
        return _NOT_AVAILABLE
    try:
        amount = Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    except InvalidOperation:
        return _NOT_AVAILABLE
    if not amount.is_finite():
        return _NOT_AVAILABLE
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,}"


def entity_url(entity_id: str) -> str:
    """Return the portal link for an entity, escaping the whole id.

    Jinja's ``urlencode`` leaves ``/`` alone, so an id containing ``/`` or
    ``..`` could change the link path; here every reserved character is
    escaped and the id stays one path segment.

    Args:
        entity_id (str): Entity identifier.

    Returns:
        str: Root-relative URL of the entity page.
    """
    return f"/entities/{quote(entity_id, safe='')}"


_TYPE_LABELS: dict[str, str] = {
    "llc": "LLC",
    "s_corporation": "S corporation",
    "non_profit": "Non-profit",
}


def entity_type_label(value: str | None) -> str:
    """Return an entity type in plain English.

    A type llc-manager adds later still reads as words: underscores become
    spaces and the first letter is capitalised.

    Args:
        value (str | None): Type word as cached, such as ``s_corporation``.

    Returns:
        str: Text for people, or an empty string when there is no type.
    """
    word = (value or "").strip().lower()
    if not word:
        return ""
    return _TYPE_LABELS.get(word) or word.replace("_", " ").capitalize()


templates.env.filters["friendly_time"] = friendly_time
templates.env.filters["friendly_date"] = friendly_date
templates.env.filters["money"] = money
templates.env.filters["entity_type"] = entity_type_label
templates.env.filters["document_url"] = document_url
templates.env.filters["entity_url"] = entity_url
templates.env.filters["amount"] = format_amount


def render(
    request: Request,
    name: str,
    *,
    section: str,
    status_code: int = 200,
    **context: Any,  # noqa: ANN401  # template context values are heterogeneous
) -> Response:
    """Render a full page with the shared navigation context.

    Templates also get ``connected``, a mapping of backend key (for example
    ``llc_manager``) to whether its URL is set, so a page can say "not
    connected yet" instead of showing an empty or failed section. The
    ``document_search`` key is True only when the embedding service and
    Qdrant each have a URL and key set and every retrieval setting parses;
    a misconfigured setting makes it False rather than failing the page.

    Args:
        request (Request): Current request (carries ``state.principal``).
        name (str): Template path under ``templates/``.
        section (str): Active navigation key.
        status_code (int): HTTP status code.
        **context (Any): Extra template variables.

    Returns:
        Response: Rendered HTML response.
    """
    principal = getattr(request.state, "principal", None)
    settings = load_settings()
    connected = {b.name: settings.is_connected(b.name) for b in BACKENDS}
    connected["document_search"] = document_search_connected()
    return templates.TemplateResponse(
        request,
        name,
        {
            "principal": principal,
            "nav_items": NAV_ITEMS,
            "section": section,
            "connected": connected,
            **context,
        },
        status_code=status_code,
    )
