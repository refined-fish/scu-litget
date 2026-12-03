"""Tier 1 open-access PDF download, strict %PDF- validation, and PDF-to-Markdown extraction."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx
import pymupdf
import pymupdf4llm

from .config import DEFAULT_UA, AppConfig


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


def _extract_citation_pdf_url(html_text: str, base_url: str) -> str | None:
    soup = BeautifulSoup(html_text, "lxml")
    meta = soup.find("meta", attrs={"name": re.compile(r"^citation_pdf_url$", re.IGNORECASE)})
    if meta and meta.get("content"):
        return urljoin(base_url, str(meta["content"]).strip())
    return None


async def download_oa_pdf(
    candidate_urls: list[str],
    dest_path: Path,
    config: AppConfig,
) -> dict[str, Any] | None:
    """Try downloading a valid open-access PDF from candidate URLs."""
    if not candidate_urls:
        return None

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "application/pdf,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    attempts: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        timeout=config.http_timeout,
        follow_redirects=True,
        headers=headers,
    ) as client:
        for url in candidate_urls:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    attempts.append({"url": url, "status": resp.status_code, "reason": "non-200"})
                    continue

                content = resp.content
                ok, pages, reason = validate_pdf_bytes(content)
                final_url = str(resp.url)

                # If landing HTML exposes citation_pdf_url, follow one hop
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if not ok and ("html" in ctype or content.lstrip()[:20].lower().startswith((b"<html", b"<!doctype"))):
                    cit_pdf = _extract_citation_pdf_url(resp.text, final_url)
                    if cit_pdf and cit_pdf != final_url:
                        r2 = await client.get(cit_pdf)
                        if r2.status_code == 200:
                            ok2, pages2, reason2 = validate_pdf_bytes(r2.content)
                            if ok2:
                                dest_path.write_bytes(r2.content)
                                return {
                                    "pdf_path": str(dest_path.resolve()),
                                    "url": str(r2.url),
                                    "page_count": pages2,
                                    "size_bytes": len(r2.content),
                                    "source": "oa_direct",
                                }
                            attempts.append({"url": cit_pdf, "status": r2.status_code, "reason": reason2})
                            continue

                if ok:
                    dest_path.write_bytes(content)
                    return {
                        "pdf_path": str(dest_path.resolve()),
                        "url": final_url,
                        "page_count": pages,
                        "size_bytes": len(content),
                        "source": "oa_direct",
                    }
                attempts.append({"url": final_url, "status": resp.status_code, "reason": reason})
            except httpx.HTTPError as exc:
                attempts.append({"url": url, "status": None, "reason": str(exc)})

    return None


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


def extract_markdown_from_pdf(
    pdf_path: Path,
    *,
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Convert a PDF file to page-anchored Markdown with outline/section/char-budget support."""
    page_md_blocks: list[str] = []
    total_pages = 0

    try:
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

    raw_md = "\n\n".join(page_md_blocks).strip()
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
