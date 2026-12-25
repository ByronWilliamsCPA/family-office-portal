# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Keep the accepted-vulnerability list honest.

An accepted vulnerability is written in four places: a dated Active entry in
``docs/known-vulnerabilities.md``, ``[tool.pip-audit]`` in ``pyproject.toml``
(read by the org reusable CI workflow) and the ``--ignore-vuln`` flags of two
workflows. An id in one place only would either hide a finding nobody recorded
or fail a build for one that was accepted.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.chat.images import ACCEPTED_FORMATS

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
_ID = re.compile(r"(?:CVE|PYSEC)-\d{4}-\d+|GHSA(?:-[0-9a-z]{4}){3}")


def _active_ids() -> set[str]:
    """Return the id each Active entry in the document is filed under."""
    text = (ROOT / "docs" / "known-vulnerabilities.md").read_text(encoding="utf-8")
    active = text.split("## Active Entries", 1)[1].split("## Resolved Entries", 1)[0]
    rows = re.findall(r"^\| CVE \| (.+) \|$", active, flags=re.MULTILINE)
    return {match.group() for row in rows if (match := _ID.search(row))}


def _pyproject_ids() -> set[str]:
    """Return ``[tool.pip-audit] ignore-vuln`` (no tomllib on Python 3.10)."""
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    table = re.search(
        r"^\[tool\.pip-audit\]\nignore-vuln = \[(.*?)^\]",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    return set(_ID.findall(table.group(1))) if table else set()


@pytest.mark.parametrize("workflow", ["security.yml", "security-analysis.yml"])
def test_every_pip_audit_call_ignores_exactly_the_active_entries(workflow: str) -> None:
    """Each ``pip-audit`` command ignores the documented ids and nothing else."""
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    joined = text.replace("\\\n", " ")
    calls = [line for line in joined.splitlines() if "uv run pip-audit" in line]

    assert calls
    for call in calls:
        assert set(re.findall(r"--ignore-vuln\s+(\S+)", call)) == _active_ids()


def test_pyproject_ignores_exactly_the_active_entries() -> None:
    """The list the org reusable CI reads matches the document."""
    assert _pyproject_ids() == _active_ids()


def test_pillow_imagemath_is_not_reachable() -> None:
    """CVE-2026-137940 stays unreachable: no ImageMath, no TIFF uploads.

    A fresh interpreter is used because another test could import the module.
    """
    probe = (
        "import sys, app.chat.images\n"
        "from PIL import Image\n"
        "Image.init()\n"
        "print('PIL.ImageMath' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    used = [
        path
        for path in (ROOT / "app").rglob("*.py")
        if "ImageMath" in path.read_text(encoding="utf-8")
    ]

    assert result.stdout.strip() == "False"
    assert used == []
    assert "TIFF" not in ACCEPTED_FORMATS
