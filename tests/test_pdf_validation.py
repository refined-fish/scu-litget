"""PDF validation and Markdown extraction tests."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from scu_litget.pdf import extract_markdown_from_pdf, validate_pdf_bytes, validate_pdf_file


def test_validate_pdf_rejects_html_and_accepts_real_pdf() -> None:
    fake_html = b"<!DOCTYPE html><html><title>Just a moment...</title><body>Cloudflare</body></html>" * 20
    ok_fake, pages_fake, reason = validate_pdf_bytes(fake_html)
    assert ok_fake is False
    assert pages_fake == 0
    assert "Missing %PDF-" in reason

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello SCU Literature Test PDF")
    real_bytes = doc.tobytes()
    doc.close()

    ok_real, pages_real, reason_real = validate_pdf_bytes(real_bytes)
    assert ok_real is True
    assert pages_real == 1
    assert reason_real == "ok"


def test_validate_and_extract_markdown_from_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Introduction\n\nThis is a test paragraph about SCU retrieval.")
    doc.save(str(pdf_path))
    doc.close()

    ok, pages, _ = validate_pdf_file(pdf_path)
    assert ok and pages == 1

    md, meta = extract_markdown_from_pdf(pdf_path)
    assert "SCU retrieval" in md
    assert meta["source"] == "pdf_markdown"
    assert meta["page_count"] == 1
