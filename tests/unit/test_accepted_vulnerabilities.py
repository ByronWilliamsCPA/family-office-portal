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

import io
import re
from pathlib import Path

import pytest
from PIL import Image, ImageMath

from app.chat.images import ACCEPTED_FORMATS, ImageError, prepare_image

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


def _picture(fmt: str) -> bytes:
    """Return a small picture; GIF and MPO get two frames, the riskiest case."""
    out = io.BytesIO()
    first = Image.new("RGB", (8, 8), (10, 20, 30))
    if fmt in {"GIF", "MPO"}:
        second = Image.new("RGB", (8, 8), (200, 20, 30))
        first.save(out, format=fmt, save_all=True, append_images=[second])
    else:
        first.save(out, format=fmt)
    return out.getvalue()


@pytest.mark.parametrize("fmt", sorted(ACCEPTED_FORMATS))
def test_preparing_a_picture_never_evaluates_imagemath(
    fmt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CVE-2026-137940 is a crash in ImageMath, which no upload reaches.

    Pillow 12 imports the module for its GIF writer, so "not imported" would be
    the wrong check; the portal only reads GIF and only writes JPEG.
    """
    raw = _picture(fmt)

    def _refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("ImageMath was evaluated while preparing an upload")

    monkeypatch.setattr(ImageMath, "lambda_eval", _refuse)
    monkeypatch.setattr(ImageMath, "unsafe_eval", _refuse)

    assert prepare_image(raw).data.startswith(b"\xff\xd8")


def test_the_advisory_tiff_is_refused_and_the_app_never_names_imagemath() -> None:
    """The crafted file is a 32-bit signed TIFF, a format the portal refuses."""
    out = io.BytesIO()
    Image.new("I", (1, 1), -(2**31)).save(out, format="TIFF")
    named = [
        path
        for path in (ROOT / "app").rglob("*.py")
        if "ImageMath" in path.read_text(encoding="utf-8")
    ]

    with pytest.raises(ImageError):
        prepare_image(out.getvalue())
    assert named == []
