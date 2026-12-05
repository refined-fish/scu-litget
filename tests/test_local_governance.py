"""Local-only governance checks.

The authoritative principles file is intentionally not in the repository. When it exists on this
machine, this test detects accidental modification without a matching checksum update. It is a
speed bump for automation, not a substitute for the human-only rule in the file itself.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "PRINCIPLES.local.md"
SHA = ROOT / "docs" / "PRINCIPLES.local.sha256"


def test_local_principles_are_gitignored_and_excluded_from_sdist() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "docs/PRINCIPLES.local.md" in gitignore
    assert "docs/PRINCIPLES.local.sha256" in gitignore

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'exclude = [' in pyproject
    assert '"/docs/PRINCIPLES.local.md"' in pyproject


def test_local_principles_checksum_if_present() -> None:
    if not DOC.is_file():
        pytest.skip("local-only principles file is not present on this machine")
    assert SHA.is_file(), "local principles checksum file is missing"
    expected = SHA.read_text(encoding="ascii").split()[0].lower()
    actual = hashlib.sha256(DOC.read_bytes()).hexdigest().lower()
    assert actual == expected, (
        "docs/PRINCIPLES.local.md changed without a human-authorized checksum update. "
        "This file is HUMAN-AUTHORIZED-ONLY; stop and ask the project owner."
    )
    text = DOC.read_text(encoding="utf-8")
    assert "HUMAN-AUTHORIZED-ONLY" in text
    assert "禁止自动修改" in text
