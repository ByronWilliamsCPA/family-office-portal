# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Write the portal's own log lines as JSON.

One object per line with ``event``, ``level`` and ``timestamp``, so a
deployment can forward ``data_stale`` and the other warnings without parsing
console text. The ``app`` package calls ``configure_logging`` when it is first
imported. Uvicorn's own lines keep uvicorn's format.

#CRITICAL: security: a traceback is written as plain text. Do not switch to
structlog's dict tracebacks or a rich console renderer: both can record local
variables, which here include balances, keys and question text. #VERIFY:
tests/unit/test_logging_setup.py.
"""

from __future__ import annotations

import structlog


def configure_logging() -> None:
    """Make every structlog line one JSON object."""
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ]
    )
