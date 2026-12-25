# SPDX-FileCopyrightText: 2026 Byron Williams
# SPDX-License-Identifier: MIT
"""Keep the Markdown files honest.

Someone fixing an outage follows the runbook's links, and other work starts from
the tables and settings in the tech spec. These tests fail when a relative link
or a heading anchor leads nowhere, and when the tech spec names other tables than
the portal creates or leaves out a setting.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import unquote

from app.db import init_schema

ROOT = Path(__file__).resolve().parents[2]
TECH_SPEC = ROOT / "docs" / "planning" / "tech-spec.md"

_FENCED_BLOCK = re.compile(
    r"^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL
)
_CODE_SPAN = re.compile(r"`+[^`]*`+")
_HEADING = re.compile(r"^#{1,6} +(.+?) *$", re.MULTILINE)
_INLINE_LINK = re.compile(r"\]\(<?([^)\s>]+)")
_LINK_DEFINITION = re.compile(r"^ {0,3}\[[^\]]+\]: +<?([^\s>]+)", re.MULTILINE)
_EXTERNAL = re.compile(r"[a-z][a-z0-9+.-]*:|//", re.IGNORECASE)


def _prose(path: Path) -> str:
    """Return a Markdown file's text without its fenced code blocks."""
    return _FENCED_BLOCK.sub("", path.read_text(encoding="utf-8"))


def _anchors(path: Path) -> set[str]:
    """Return the anchors GitHub gives the headings of a Markdown file."""
    anchors: set[str] = set()
    for heading in _HEADING.findall(_prose(path)):
        words = re.sub(r"\]\([^)]*\)", "", heading).lower()
        slug = base = re.sub(r"[^\w\- ]", "", words).replace(" ", "-")
        repeat = 0
        while slug in anchors:
            repeat += 1
            slug = f"{base}-{repeat}"
        anchors.add(slug)
    return anchors


def _broken_links(path: Path) -> list[str]:
    """Return the relative links in a Markdown file that lead nowhere."""
    text = _CODE_SPAN.sub("", _prose(path))
    broken: list[str] = []
    for link in _INLINE_LINK.findall(text) + _LINK_DEFINITION.findall(text):
        if _EXTERNAL.match(link):
            continue
        name, _, anchor = unquote(link).partition("#")
        target = path.parent / name if name else path
        if not target.exists() or (
            anchor and target.suffix == ".md" and anchor not in _anchors(target)
        ):
            broken.append(link)
    return broken


def test_link_check_reports_only_what_is_broken(tmp_path: Path) -> None:
    """The check itself works, so an empty result below means something."""
    (tmp_path / "other.md").write_text(
        "# Set up\n\n## `POST /x`: *why*, and how\n\n## Set up\n", encoding="utf-8"
    )
    page = tmp_path / "page.md"
    page.write_text(
        "# Here\n\n[a](other.md) [b](other.md#set-up-1) [c](#here) "
        "[d](other.md#post-x-why-and-how 'title') [e](https://example.com/#x)\n"
        "`[code](nowhere.md)`\n\n```text\n# [fenced](nowhere.md)\n```\n\n"
        "[f](missing.md) [g](other.md#gone) [h](#fenced) [i][ref]\n\n"
        "[ref]: missing-too.md\n",
        encoding="utf-8",
    )
    assert _broken_links(page) == [
        "missing.md",
        "other.md#gone",
        "#fenced",
        "missing-too.md",
    ]


def test_relative_links_and_heading_anchors_resolve() -> None:
    """Every relative link in a tracked Markdown file leads somewhere."""
    # Tracked files only, so a scratch note in a working copy fails nobody.
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.md"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    files = [name for name in listed.split("\0") if name]
    assert "README.md" in files
    broken = [
        f"{name}: {link}" for name in files for link in _broken_links(ROOT / name)
    ]
    assert not broken, "\n".join(broken)


def test_tech_spec_lists_the_tables_the_portal_creates(tmp_path: Path) -> None:
    """The schema section has every table of a fresh database, and no others."""
    database = tmp_path / "portal.db"
    init_schema(str(database))
    conn = sqlite3.connect(database)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        created = {name for (name,) in rows if not name.startswith("sqlite_")}
    finally:
        conn.close()
    spec = TECH_SPEC.read_text(encoding="utf-8")
    assert (
        set(re.findall(r"^CREATE TABLE (\w+) \(", spec, flags=re.MULTILINE)) == created
    )


def test_tech_spec_names_every_setting() -> None:
    """Every setting in ``.env.example`` is in the tech spec.

    ``test_env_example.py`` ties that file to the settings the code reads.
    """
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    names = re.findall(r"^(?:# )?([A-Z][A-Z0-9_]*)=", example, flags=re.MULTILINE)
    spec = TECH_SPEC.read_text(encoding="utf-8")
    assert names
    assert [name for name in names if f"`{name}`" not in spec] == []
