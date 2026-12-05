"""Optional local captcha OCR for the SCU IDaaS image challenge.

The OCR engine is `ddddocr` (pinned by the optional `ocr` extra). It runs fully locally; no image
or text leaves the machine. If the dependency is absent or recognition fails, callers fall back to
the terminal image + human input, so this never makes login less reliable.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any


def ocr_available() -> bool:
    try:
        import ddddocr  # noqa: F401
    except Exception:
        return False
    return True


@lru_cache(maxsize=1)
def _engine() -> Any:
    import ddddocr

    # `show_ad=False` keeps stdout clean for JSON CLI output.
    try:
        return ddddocr.DdddOcr(show_ad=False)
    except TypeError:  # older versions
        return ddddocr.DdddOcr()


def solve_captcha(png_bytes: bytes) -> str:
    """Return the recognized text, or an empty string when unavailable/low confidence."""
    if not png_bytes:
        return ""
    try:
        text = _engine().classification(png_bytes)
    except Exception:
        return ""
    text = "".join(ch for ch in str(text).strip().lower() if ch.isalnum())
    return text if len(text) >= 3 else ""
