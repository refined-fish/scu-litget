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


async def test_fetch_institutional_text_preserves_full_markdown_and_reuses_cache(
    tmp_path: Path, monkeypatch: object
) -> None:
    from unittest.mock import AsyncMock

    import pytest

    from scu_litget import institutional
    from scu_litget.config import AppConfig
    from scu_litget.models import AccessPlan, PaperMetadata

    mp = pytest.MonkeyPatch()
    cfg = AppConfig(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "out",
    )
    meta = PaperMetadata(
        title="Sample Paper",
        abstract="Synthesized abstract text.",
        doi="10.1038/s41586-024-00001-x",
    )
    plan = AccessPlan(recommended_tier="scu_webvpn", scu_channel="webvpn")
    sec_intro = "Introduction paragraph content. " * 40
    sec_methods = "Detailed experimental methods content. " * 45
    html = (
        "<html><body><article>"
        f"<section><h2>Main</h2><p>{sec_intro}</p></section>"
        f"<section><h2>Methods</h2><p>{sec_methods}</p></section>"
        "</article></body></html>"
    )
    mock_html = AsyncMock(return_value=("https://example.org/article", html))
    mp.setattr(institutional, "fetch_institutional_html", mock_html)

    md_path = tmp_path / "out" / "10.1038_s41586-024-00001-x.md"
    pdf_path = tmp_path / "out" / "10.1038_s41586-024-00001-x.pdf"

    try:
        # 1) Outline call writes full Markdown to disk while returning only outline
        out_md, out_meta = await institutional.fetch_institutional_text(
            meta, plan, md_path, pdf_path, cfg, outline=True
        )
        assert "## Outline" in out_md
        assert out_meta["outline"] is True
        assert mock_html.await_count == 1
        disk_after_outline = md_path.read_text(encoding="utf-8")
        assert "## Main" in disk_after_outline and "## Methods" in disk_after_outline

        # 2) Subsequent section-filtered + max_chars call reuses local cache (0 new browser fetches)
        #    and does NOT overwrite the full Markdown file on disk.
        sec_md, sec_meta = await institutional.fetch_institutional_text(
            meta,
            plan,
            md_path,
            pdf_path,
            cfg,
            sections_filter=["Methods"],
            max_chars=300,
        )
        assert mock_html.await_count == 1
        assert sec_meta.get("cached") is True
        assert sec_meta["truncated"] is True
        assert "## Methods" in sec_md and "## Main" not in sec_md
        disk_after_sections = md_path.read_text(encoding="utf-8")
        assert "## Main" in disk_after_sections and "## Methods" in disk_after_sections
    finally:
        mp.undo()


async def test_fetch_institutional_text_reuses_existing_valid_pdf_on_fallback(
    tmp_path: Path, monkeypatch: object
) -> None:
    from unittest.mock import AsyncMock

    import pytest

    from scu_litget import institutional
    from scu_litget.config import AppConfig
    from scu_litget.models import AccessPlan, PaperMetadata

    mp = pytest.MonkeyPatch()
    cfg = AppConfig(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "out",
    )
    meta = PaperMetadata(title="PDF Only Paper", doi="10.1000/pdfonly")
    plan = AccessPlan(recommended_tier="scu_webvpn", scu_channel="webvpn")

    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)
    pdf_path = out_dir / "10.1000_pdfonly.pdf"
    md_path = out_dir / "10.1000_pdfonly.md"

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Methods\n\nCached local PDF full text content " * 12)
    doc.save(str(pdf_path))
    doc.close()

    mp.setattr(institutional, "fetch_institutional_html", AsyncMock(return_value=("https://example.org", "<html></html>")))
    mock_fetch_pdf = AsyncMock()
    mp.setattr(institutional, "fetch_institutional_pdf", mock_fetch_pdf)

    try:
        md_out, render_meta = await institutional.fetch_institutional_text(
            meta, plan, md_path, pdf_path, cfg
        )
        mock_fetch_pdf.assert_not_awaited()
        assert render_meta["source"] == "local_cache+pdf_markdown"
        assert "Cached local PDF full text content" in md_out
    finally:
        mp.undo()
