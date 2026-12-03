"""Unit tests for JATS XML parsing, asset extraction, and strict PDF validation."""

from __future__ import annotations

import pymupdf

from scu_lit.fulltext_oa import format_jats_markdown, parse_jats_xml
from scu_lit.pdf_oa import validate_pdf_bytes

SAMPLE_JATS = """<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front>
    <article-meta>
      <title-group><article-title>Sample Paper Title</article-title></title-group>
      <abstract><p>Short abstract text.</p></abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Introduction</title>
      <p>Intro paragraph one.</p>
    </sec>
    <sec>
      <title>Methods</title>
      <p>Method details here.</p>
      <table-wrap id="T1">
        <label>Table 1</label>
        <caption><p>Group summary</p></caption>
        <table>
          <thead><tr><th>Group</th><th>N</th></tr></thead>
          <tbody><tr><td>Control</td><td>10</td></tr></tbody>
        </table>
        <table-wrap-foot><p>Mean values shown.</p></table-wrap-foot>
      </table-wrap>
      <fig id="F1">
        <label>Figure 1</label>
        <caption><p>Microscopy panel.</p></caption>
        <graphic xlink:href="fig1.jpg"/>
      </fig>
    </sec>
    <sec>
      <title>Results</title>
      <p>Results paragraph with key finding.</p>
    </sec>
  </body>
  <back>
    <sec>
      <title>Supplementary Information</title>
      <supplementary-material id="S1" xlink:href="supp1.docx">
        <label>Supplementary Data 1</label>
        <caption><p>Raw blot scans.</p></caption>
      </supplementary-material>
    </sec>
  </back>
</article>
"""


def test_parse_jats_sections_tables_and_assets() -> None:
    parsed = parse_jats_xml(SAMPLE_JATS, "PMC123456")
    assert parsed.title == "Sample Paper Title"
    assert parsed.abstract == "Short abstract text."
    assert [s.title for s in parsed.sections] == ["Introduction", "Methods", "Results"]
    assert len(parsed.assets) == 2

    fig = next(a for a in parsed.assets if a.kind == "figure")
    assert fig.url == "https://pmc.ncbi.nlm.nih.gov/articles/instance/123456/bin/fig1.jpg"
    sup = next(a for a in parsed.assets if a.kind == "supplement")
    assert sup.url == "https://pmc.ncbi.nlm.nih.gov/articles/instance/123456/bin/supp1.docx"

    outline_md, outline_meta = format_jats_markdown(parsed, outline=True)
    assert outline_meta["outline"] is True
    assert "## Outline" in outline_md
    assert "Methods" in outline_md

    methods_md, methods_meta = format_jats_markdown(parsed, sections_filter=["methods"])
    assert "Method details here." in methods_md
    assert "| Group | N |" in methods_md
    assert "Results paragraph" not in methods_md
    assert methods_meta["section_count"] == 1


def test_validate_pdf_rejects_html_and_accepts_real_pdf() -> None:
    fake_html = b"<!DOCTYPE html><html><title>Just a moment...</title><body>Cloudflare</body></html>" * 20
    ok_fake, pages_fake, reason = validate_pdf_bytes(fake_html)
    assert ok_fake is False
    assert pages_fake == 0
    assert "Missing %PDF-" in reason

    # Build a minimal real 1-page PDF in memory using PyMuPDF
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello SCU Literature Test PDF")
    real_bytes = doc.tobytes()
    doc.close()

    ok_real, pages_real, reason_real = validate_pdf_bytes(real_bytes)
    assert ok_real is True
    assert pages_real == 1
    assert reason_real == "ok"
