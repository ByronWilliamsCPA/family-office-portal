# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Cached data stays readable when nothing more can be written to disk.

A file-size limit of zero in a child process stands in for a full disk: no
file can grow, so SQLite cannot create its ``-wal`` and ``-shm`` files.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("resource", reason="file-size limits are a Unix feature")

_ROOT = Path(__file__).resolve().parents[2]

# Start the real app, then forbid all file growth and read the cache.
_CHILD = """
import asyncio, resource, signal
from app import cache
from app.main import app

async def main():
    async with app.router.lifespan_context(app):
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, hard))
        try:
            rows = await cache.get_entities()
            print("read", [row["name"] for row in rows], flush=True)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))

asyncio.run(main())
"""


def test_pages_can_be_read_with_no_room_to_write(
    portal_env: dict[str, str], tmp_db_path: Path
) -> None:
    """The app keeps the files a reader needs in place while it runs."""
    with closing(sqlite3.connect(tmp_db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO entities (id, name, fetched_at) "
            "VALUES ('e1', 'Example LLC', '2026-01-01T00:00:00+00:00')"
        )
    env = {**os.environ, **portal_env, "SCHEDULER_ENABLED": "false"}

    result = subprocess.run(  # fixed interpreter and script
        [sys.executable, "-c", _CHILD],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert "read ['Example LLC']" in result.stdout, result.stderr[-2000:]
    assert result.returncode == 0, result.stderr[-2000:]
