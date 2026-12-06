"""Strict %PDF- validation and PDF-to-Markdown extraction."""

from __future__ import annotations

import contextlib
import re
import sys
from pathlib import Path
from typing import Any

import pymupdf
import pymupdf4llm

# Route PyMuPDF/pymupdf4llm parser notices to Python logging so CLI stdout stays pure JSON.
try:
    pymupdf.set_messages(pylogging=True)
except Exception:
    pass


def validate_pdf_bytes(data: bytes) -> tuple[bool, int, str]:
    """Verify bytes represent a real, non-empty PDF document (rejects HTML interstitials/corrupt payloads)."""
    if not data or len(data) < 512:
        return False, 0, "Payload too small to be a valid PDF"

    head = data[:1024]
    if b"%PDF-" not in head:
        snippet = head.decode("utf-8", errors="replace").strip()[:120]
        return False, 0, f"Missing %PDF- header (looks like: {snippet!r})"

    try:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            pages = int(doc.page_count)
            if pages < 1:
                return False, 0, "PDF contains 0 pages"
            return True, pages, "ok"
    except Exception as exc:
        return False, 0, f"PyMuPDF failed to parse PDF: {exc}"


def validate_pdf_file(path: Path) -> tuple[bool, int, str]:
    """Verify an existing PDF file on disk."""
    if not path.is_file():
        return False, 0, "File does not exist"
    try:
        return validate_pdf_bytes(path.read_bytes())
    except OSError as exc:
        return False, 0, f"Read error: {exc}"


def _split_markdown_sections(full_md: str) -> list[tuple[str, str]]:
    """Split Markdown by heading lines (# / ## / ###) or page markers for outline/section filtering."""
    sections: list[tuple[str, str]] = []
    curr_title = "Document Start"
    curr_lines: list[str] = []

    for line in full_md.splitlines():
        if re.match(r"^#{1,3}\s+\S", line):
            if curr_lines:
                sections.append((curr_title, "\n".join(curr_lines).strip()))
            curr_title = re.sub(r"^#{1,3}\s+", "", line).strip()
            curr_lines = []
        else:
            curr_lines.append(line)

    if curr_lines or not sections:
        sections.append((curr_title, "\n".join(curr_lines).strip()))
    return sections


def extract_raw_markdown_from_pdf(pdf_path: Path) -> tuple[str, int]:
    """Extract full page-anchored Markdown and total page count from a local PDF file."""
    page_md_blocks: list[str] = []
    total_pages = 0

    try:
        with contextlib.redirect_stdout(sys.stderr):
            chunks = pymupdf4llm.to_markdown(str(pdf_path), page_chunks=True)
        if isinstance(chunks, list) and chunks:
            total_pages = len(chunks)
            for idx, ch in enumerate(chunks, start=1):
                txt = (ch.get("text") or "").strip() if isinstance(ch, dict) else str(ch).strip()
                if txt:
                    page_md_blocks.append(f"<!-- Page {idx} -->\n\n{txt}")
    except Exception:
        page_md_blocks = []

    if not page_md_blocks:
        with pymupdf.open(str(pdf_path)) as doc:
            total_pages = int(doc.page_count)
            for idx, page in enumerate(doc, start=1):
                txt = page.get_text("text").strip()
                if txt:
                    page_md_blocks.append(f"## Page {idx}\n\n{txt}")

    return "\n\n".join(page_md_blocks).strip(), total_pages


def render_pdf_markdown_view(
    raw_md: str,
    *,
    total_pages: int = 0,
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Slice a full PDF Markdown string into outline, filtered sections, or character-budgeted view."""
    terms = [s.strip().lower() for s in (sections_filter or []) if s.strip()]
    sec_list = _split_markdown_sections(raw_md)

    if terms:
        sec_list = [(t, body) for t, body in sec_list if any(term in t.lower() for term in terms)]

    if outline:
        outline_lines = ["## PDF Outline", ""]
        for title, body in sec_list:
            outline_lines.append(f"- {title} (~{len(body)} chars)")
        md_out = "\n".join(outline_lines).strip() + "\n"
        return md_out, {
            "source": "pdf_markdown",
            "page_count": total_pages,
            "outline": True,
            "section_count": len(sec_list),
            "truncated": False,
        }

    if terms:
        selected_md = "\n\n".join(f"## {t}\n\n{b}" for t, b in sec_list).strip()
    else:
        selected_md = raw_md

    truncated = False
    if max_chars is not None and len(selected_md) > max_chars:
        selected_md = selected_md[:max_chars].rstrip() + "\n\n...[truncated]"
        truncated = True

    md_out = selected_md + "\n" if selected_md else ""
    return md_out, {
        "source": "pdf_markdown",
        "page_count": total_pages,
        "outline": False,
        "section_count": len(sec_list),
        "truncated": truncated,
        "char_count": len(md_out),
    }


def extract_markdown_from_pdf(
    pdf_path: Path,
    *,
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Convert a PDF file to page-anchored Markdown with outline/section/char-budget support."""
    raw_md, total_pages = extract_raw_markdown_from_pdf(pdf_path)
    return render_pdf_markdown_view(
        raw_md,
        total_pages=total_pages,
        outline=outline,
        sections_filter=sections_filter,
        max_chars=max_chars,
    )
