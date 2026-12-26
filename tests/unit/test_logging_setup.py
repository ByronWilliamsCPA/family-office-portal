# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""The portal's log lines are JSON and never carry local variables."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

_RAISE = """
import structlog

def work():
    balance = "12" + "34567.89"
    raise ValueError("boom")

try:
    work()
except ValueError:
    structlog.get_logger("t").exception("work_failed", service="demo")
"""


def _run(code: str, env: dict[str, str] | None = None) -> str:
    # A fresh interpreter, so no earlier test's logging setup is in force.
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
        env={**os.environ, **(env or {})},
        timeout=60,
    )
    return done.stdout


def test_a_line_is_one_json_object_with_the_traceback_as_text() -> None:
    """Forwarders read fields; a traceback must not record local values."""
    out = _run(
        "from app.logging_setup import configure_logging\n"
        "configure_logging()\n" + _RAISE
    )
    lines = out.strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["event"] == "work_failed"
    assert entry["level"] == "error"
    assert entry["service"] == "demo"
    assert entry["timestamp"].endswith("Z")
    assert "ValueError: boom" in entry["exception"]
    assert "1234567.89" not in out


@pytest.mark.usefixtures("portal_env")
def test_starting_the_app_sets_the_format() -> None:
    """The production entry point gets it without asking."""
    out = _run(
        "import app.main, structlog\n"
        "structlog.get_logger('t').warning('probe_event', n=1)\n"
    )
    assert json.loads(out.strip().splitlines()[-1])["event"] == "probe_event"


@pytest.mark.parametrize(
    ("module", "arguments"),
    [
        ("app.backup", ["/nonexistent-directory"]),
        ("app.retrieval.indexer", []),
        ("app.retrieval.tax_law", []),
    ],
)
def test_each_command_writes_json(module: str, arguments: list[str]) -> None:
    """A command that cannot start says so in the same format."""
    unset = dict.fromkeys(
        ("SQLITE_PATH", "EMBED_BASE_URL", "QDRANT_URL", "CHUNKS_DIR", "TAX_LAW_PATH"),
        "",
    )
    done = subprocess.run(
        [sys.executable, "-m", module, *arguments],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env={**os.environ, **unset},
        timeout=60,
    )
    assert done.returncode == 2, done.stderr[-2000:]
    entries = [json.loads(line) for line in done.stdout.splitlines() if line]
    assert entries
    assert all("event" in entry and "level" in entry for entry in entries)
