# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Keep what people search for out of the server's request log.

uvicorn's access log prints each request's full target, and the Documents
search sends the words typed so far in the query string. Those can name a
person or a private paper, so every query string is cut from the request line
before it is written. The path stays, so the log is still useful.

#ASSUME: security: uvicorn passes the request target in the log record's
arguments (``uvicorn.access`` for HTTP, ``uvicorn.error`` for WebSocket
lines), which is what the filter rewrites.
#VERIFY: tests/unit/test_access_log.py runs a real uvicorn server and reads
its output, so an upgrade that moves the target fails the build. The reverse
proxy writes its own access log, which this cannot reach.
#EDGE: security: ``--log-level trace`` makes uvicorn log each whole request,
query string included, through another logger.
#VERIFY: the deployment does not set that level (the Dockerfile does not).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

# A request target cannot hold a space, so everything from "?" up to the next
# space is the query string.
_QUERY = re.compile(r"\?\S*")
_LOGGERS = ("uvicorn.access", "uvicorn.error")


def _clean(value: object) -> object:
    return _QUERY.sub("", value) if isinstance(value, str) else value


class DropQueryString(logging.Filter):
    """Remove query strings from a log record without dropping the record."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record's text so it holds no query string.

        The arguments are cleaned one by one and kept in place, because
        uvicorn's formatter unpacks them by position. A record with no
        arguments carries its text in the message itself.

        Args:
            record (logging.LogRecord): Record about to be written.

        Returns:
            bool: Always True; the request is still logged.
        """
        args = record.args
        if isinstance(args, Mapping):
            record.args = {key: _clean(item) for key, item in args.items()}
        elif args:
            record.args = tuple(_clean(item) for item in args)
        else:
            record.msg = _clean(record.msg)
        return True


_FILTER = DropQueryString()


def install_access_log_filter() -> None:
    """Attach the filter to uvicorn's loggers; calling again changes nothing."""
    for name in _LOGGERS:
        logging.getLogger(name).addFilter(_FILTER)
