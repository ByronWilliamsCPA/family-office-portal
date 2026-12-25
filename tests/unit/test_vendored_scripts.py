# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Vendored scripts are byte for byte the published files.

Each checksum is written once, in the ``REUSE.toml`` note about the file, and
read from there, so the note and the check cannot disagree.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VENDORED = sorted(path.name for path in (ROOT / "static").glob("*.min.js"))


def _recorded_sha256(name: str) -> str:
    """Return the checksum noted for one vendored file.

    Args:
        name (str): File name under ``static/``.

    Returns:
        str: The sha256 in the comment just above the file's annotation.
    """
    text = (ROOT / "REUSE.toml").read_text(encoding="utf-8")
    before, found, _ = text.partition(f'path = "static/{name}"')
    assert found, f"REUSE.toml has no annotation for static/{name}"
    note = before.rsplit("\n\n", 1)[-1]
    hashes = re.findall(r"sha256\s+([0-9a-f]{64})\b", note.replace("#", " "))
    assert len(hashes) == 1, f"expected one sha256 in the note for {name}"
    return hashes[0]


def test_the_expected_scripts_are_vendored() -> None:
    """A new vendored script is noticed here and needs its own note."""
    assert VENDORED == ["chart.umd.min.js", "htmx.min.js"]


@pytest.mark.parametrize("name", VENDORED)
def test_vendored_script_matches_its_recorded_checksum(name: str) -> None:
    """A changed byte, even a trailing newline, fails."""
    content = (ROOT / "static" / name).read_bytes()
    assert hashlib.sha256(content).hexdigest() == _recorded_sha256(name)
