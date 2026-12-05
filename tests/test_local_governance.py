"""Local-only governance checks.

The authoritative principles file is intentionally not in the repository and may be edited manually
by the project owner (no SHA-256 lock file is used). This test ensures it stays excluded from git
and build distributions.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "PRINCIPLES.local.md"


def test_local_principles_are_gitignored_and_excluded_from_sdist() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "docs/PRINCIPLES.local.md" in gitignore

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'exclude = [' in pyproject
    assert '"/docs/PRINCIPLES.local.md"' in pyproject


def test_local_principles_header_if_present() -> None:
    if not DOC.is_file():
        pytest.skip("local-only principles file is not present on this machine")
    text = DOC.read_text(encoding="utf-8")
    assert "HUMAN-AUTHORIZED-ONLY" in text
    assert "禁止自动修改" in text
