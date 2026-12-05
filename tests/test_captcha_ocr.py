"""Tests for the optional local captcha OCR wrapper."""

from __future__ import annotations

import pytest

from scu_litget import captcha_ocr


class _FakeEngine:
    def __init__(self, text: str | None = None, *, raise_exc: bool = False) -> None:
        self.text = text
        self.raise_exc = raise_exc

    def classification(self, png: bytes) -> str:
        if self.raise_exc:
            raise RuntimeError("boom")
        return self.text or ""


def test_solve_captcha_normalizes_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(captcha_ocr, "_engine", lambda: _FakeEngine(" A8-JX "))
    assert captcha_ocr.solve_captcha(b"png") == "a8jx"


def test_solve_captcha_rejects_empty_and_short(monkeypatch: pytest.MonkeyPatch) -> None:
    assert captcha_ocr.solve_captcha(b"") == ""
    monkeypatch.setattr(captcha_ocr, "_engine", lambda: _FakeEngine("ab"))
    assert captcha_ocr.solve_captcha(b"png") == ""


def test_solve_captcha_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(captcha_ocr, "_engine", lambda: _FakeEngine(raise_exc=True))
    assert captcha_ocr.solve_captcha(b"png") == ""
