"""Tier 2 SCU institutional PDF & full-text acquisition via WebVPN and CARSI fallback."""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import Page, Response

from .browser_auth import (
    HumanVerificationRequiredError,
    ScuAuthRequiredError,
    detect_challenge_gate,
    load_site_list_cache,
    open_browser_context,
)
from .config import CARSI_DS_URL, AppConfig
from .models import AccessPlan, PaperMetadata
from .pdf_oa import extract_markdown_from_pdf, validate_pdf_bytes, validate_pdf_file
from .webvpn import to_webvpn_url


_HTTPS_UPGRADE_PUBLISHERS = {
    "www.sciencedirect.com",
    "www.cell.com",
    "link.springer.com",
    "www.nature.com",
    "onlinelibrary.wiley.com",
    "jamanetwork.com",
    "academic.oup.com",
    "www.tandfonline.com",
    "journals.sagepub.com",
    "pubs.acs.org",
    "pubs.rsc.org",
    "ieeexplore.ieee.org",
    "kns.cnki.net",
}


def _upgrade_http_if_known(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() == "http" and (parsed.hostname or "").lower() in _HTTPS_UPGRADE_PUBLISHERS:
        return url.replace("http://", "https://", 1)
    return url


def build_institutional_target_url(meta: PaperMetadata, plan: AccessPlan) -> str:
    """Determine the best target URL for institutional retrieval (WebVPN first, then original/CARSI)."""
    if meta.doi and meta.doi.lower().startswith(("10.1038/", "10.1007/")) and plan.scu_channel == "webvpn":
        return to_webvpn_url(f"https://link.springer.com/article/{meta.doi}")
    if plan.scu_channel == "webvpn" and plan.webvpn_target_url:
        upgraded = _upgrade_http_if_known(meta.landing_url) if meta.landing_url else ""
        if upgraded and upgraded != meta.landing_url:
            return to_webvpn_url(upgraded)
        return plan.webvpn_target_url
    if meta.pii:
        return to_webvpn_url(f"https://www.sciencedirect.com/science/article/pii/{meta.pii}")
    if meta.landing_url:
        return meta.landing_url
    if meta.doi:
        return f"https://doi.org/{meta.doi}"
    raise ValueError("Paper lacks both landing URL and DOI for institutional retrieval.")


def _find_cached_library_entry(config: AppConfig, domain: str | None) -> str | None:
    if not domain:
        return None
    sites = load_site_list_cache(config)
    low_dom = domain.lower()
    keywords = [p for p in low_dom.split(".") if p not in ("www", "com", "org", "edu", "cn", "net")]
    for site in sites:
        name = str(site.get("name") or "").lower()
        url = str(site.get("url") or "")
        if low_dom in url.lower() or any(kw and len(kw) >= 4 and kw in name for kw in keywords):
            return url
    return None


async def _ensure_no_gate(page: Page, *, headed: bool, wait_human_sec: float = 120.0) -> None:
    """Check for anti-bot challenge or SCU login redirect; in headed mode allow human completion."""
    gate = await detect_challenge_gate(page)
    if not gate:
        return

    if not headed:
        if gate["kind"] == "scu_auth_required":
            raise ScuAuthRequiredError(gate["message"])
        raise HumanVerificationRequiredError(
            gate["message"],
            url=page.url,
            reason=gate["reason"],
        )

    # In headed mode, passively wait for the user to finish verification or login manually.
    deadline = asyncio.get_running_loop().time() + wait_human_sec
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(1.5)
        gate = await detect_challenge_gate(page)
        if not gate:
            return

    if gate["kind"] == "scu_auth_required":
        raise ScuAuthRequiredError(gate["message"])
    raise HumanVerificationRequiredError(gate["message"], url=page.url, reason=gate["reason"])


def _candidate_pdf_urls_from_page(page_url: str, html_text: str, meta: PaperMetadata) -> list[str]:
    soup = BeautifulSoup(html_text, "lxml")
    candidates: list[str] = []

    # 1. Standard academic <meta name="citation_pdf_url">
    for meta_tag in soup.find_all("meta", attrs={"name": re.compile(r"^citation_pdf_url$", re.IGNORECASE)}):
        if meta_tag.get("content"):
            candidates.append(urljoin(page_url, str(meta_tag["content"]).strip()))

    # 2. Publisher-specific deterministic patterns (preserving WebVPN origin if active)
    parsed = urlparse(page_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    low_url = page_url.lower()

    if "sciencedirect" in low_url or meta.pii:
        pii = meta.pii
        if not pii:
            m = re.search(r"/pii/([A-Z0-9]+)", page_url, re.IGNORECASE)
            pii = m.group(1) if m else None
        if pii:
            candidates.append(f"{origin}/science/article/pii/{pii}/pdfft?isDTMRedir=true&download=true")
            candidates.append(f"{origin}/science/article/pii/{pii}/pdf")

    if meta.doi and meta.doi.lower().startswith(("10.1038/", "10.1007/")) and ".webvpn.scu.edu.cn" in low_url:
        candidates.append(
            f"https://https-link-springer-com-443.webvpn.scu.edu.cn/content/pdf/{quote(meta.doi, safe='/')}.pdf"
        )

    if "springer" in low_url and meta.doi:
        candidates.append(f"{origin}/content/pdf/{quote(meta.doi, safe='/')}.pdf")

    if "nature.com" in low_url:
        art_m = re.search(r"(/articles/[A-Za-z0-9._-]+)", parsed.path)
        if art_m:
            candidates.append(f"{origin}{art_m.group(1)}.pdf")

    if "wiley" in low_url and meta.doi:
        candidates.append(f"{origin}/doi/pdfdirect/{quote(meta.doi, safe='/')}?download=true")

    if "tandfonline" in low_url and meta.doi:
        candidates.append(f"{origin}/doi/pdf/{quote(meta.doi, safe='/')}?download=true")

    if "sagepub" in low_url and meta.doi:
        candidates.append(f"{origin}/doi/pdf/{quote(meta.doi, safe='/')}?download=true")

    if "pubs.acs.org" in low_url and meta.doi:
        candidates.append(f"{origin}/doi/pdf/{quote(meta.doi, safe='/')}")

    # 3. Anchor tags inside DOM pointing to PDF endpoints
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True).lower()
        low_href = href.lower()
        if (
            any(tok in low_href for tok in ("pdfft", "pdfdirect", "/content/pdf/", ".pdf"))
            or ("pdf" in txt and ("download" in txt or "view" in txt or "下载" in txt))
        ):
            candidates.append(urljoin(page_url, href))

    seen: set[str] = set()
    unique: list[str] = []
    for u in candidates:
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            unique.append(u)
    return unique


async def _find_and_click_pdf_button(page: Page, dest_path: Path, timeout_ms: int) -> dict[str, Any] | None:
    selectors = [
        "a[href*='pdfft']",
        "a[href*='pdfdirect']",
        "a[data-track-action='download pdf']",
        "a[aria-label*='PDF' i]",
        "a:has-text('View PDF')",
        "a:has-text('Download PDF')",
        "a:has-text('PDF下载')",
        "#pdfDown",
    ]
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if await loc.count() == 0 or not await loc.is_visible():
                continue
            async with page.expect_download(timeout=timeout_ms) as dl_info:
                await loc.click()
            dl = await dl_info.value
            await dl.save_as(str(dest_path))
            ok, pages, _ = validate_pdf_file(dest_path)
            if ok:
                return {
                    "pdf_path": str(dest_path.resolve()),
                    "url": dl.url,
                    "page_count": pages,
                    "size_bytes": dest_path.stat().st_size,
                    "source": "scu_browser_download",
                }
            if dest_path.is_file():
                dest_path.unlink(missing_ok=True)
        except Exception:
            continue
    return None


async def fetch_institutional_pdf(
    meta: PaperMetadata,
    plan: AccessPlan,
    dest_path: Path,
    config: AppConfig,
    *,
    headed: bool = False,
) -> dict[str, Any]:
    """Download a paywalled paper PDF via authenticated SCU WebVPN or CARSI browser context."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    target_url = build_institutional_target_url(meta, plan)
    timeout_ms = int(config.browser_timeout * 1000)

    captured_pdfs: list[tuple[str, bytes]] = []

    async def _on_response(resp: Response) -> None:
        try:
            ctype = (resp.headers.get("content-type") or "").lower()
            if resp.status == 200 and ("application/pdf" in ctype or resp.url.lower().endswith(".pdf")):
                body = await resp.body()
                ok, _, _ = validate_pdf_bytes(body)
                if ok:
                    captured_pdfs.append((resp.url, body))
        except Exception:
            pass

    async with open_browser_context(config, headed=headed, require_auth=not headed) as (_, context, page):
        page.on("response", _on_response)

        # If CARSI channel and site list has a dedicated portal entry, try it only as metadata/fallback
        await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        await page.wait_for_timeout(1500)
        await _ensure_no_gate(page, headed=headed)

        # Check if response interceptor already captured a direct PDF stream
        if captured_pdfs:
            src_url, pdf_bytes = captured_pdfs[0]
            _, pages, _ = validate_pdf_bytes(pdf_bytes)
            dest_path.write_bytes(pdf_bytes)
            return {
                "pdf_path": str(dest_path.resolve()),
                "url": src_url,
                "page_count": pages,
                "size_bytes": len(pdf_bytes),
                "source": f"scu_{plan.scu_channel}_intercept",
            }

        html_text = await page.content()
        pdf_urls = _candidate_pdf_urls_from_page(page.url, html_text, meta)

        # 1. Try direct HTTP fetch inside the authenticated Playwright browser context
        for pdf_url in pdf_urls:
            try:
                api_resp = await context.request.get(
                    pdf_url,
                    headers={"Referer": page.url, "Accept": "application/pdf,*/*;q=0.8"},
                    timeout=timeout_ms,
                )
                if api_resp.status == 200:
                    data = await api_resp.body()
                    ok, pages, _ = validate_pdf_bytes(data)
                    if ok:
                        dest_path.write_bytes(data)
                        return {
                            "pdf_path": str(dest_path.resolve()),
                            "url": api_resp.url,
                            "page_count": pages,
                            "size_bytes": len(data),
                            "source": f"scu_{plan.scu_channel}_request",
                        }
            except Exception:
                continue

        # 2. Try clicking download triggers via expect_download (handles signed redirect chains)
        dl_res = await _find_and_click_pdf_button(page, dest_path, timeout_ms)
        if dl_res:
            dl_res["source"] = f"scu_{plan.scu_channel}_download"
            return dl_res

        # 3. Last attempt: navigate to candidate PDF URLs in page (triggers browser PDF viewer/download)
        for pdf_url in pdf_urls[:3]:
            try:
                async with page.expect_download(timeout=min(timeout_ms, 15000)) as dl_info:
                    await page.goto(pdf_url, wait_until="commit", timeout=min(timeout_ms, 15000))
                dl = await dl_info.value
                await dl.save_as(str(dest_path))
                ok, pages, _ = validate_pdf_file(dest_path)
                if ok:
                    return {
                        "pdf_path": str(dest_path.resolve()),
                        "url": dl.url,
                        "page_count": pages,
                        "size_bytes": dest_path.stat().st_size,
                        "source": f"scu_{plan.scu_channel}_nav_download",
                    }
                dest_path.unlink(missing_ok=True)
            except Exception:
                await _ensure_no_gate(page, headed=headed)
                if captured_pdfs:
                    src_url, pdf_bytes = captured_pdfs[-1]
                    _, pages, _ = validate_pdf_bytes(pdf_bytes)
                    dest_path.write_bytes(pdf_bytes)
                    return {
                        "pdf_path": str(dest_path.resolve()),
                        "url": src_url,
                        "page_count": pages,
                        "size_bytes": len(pdf_bytes),
                        "source": f"scu_{plan.scu_channel}_nav_intercept",
                    }

        hint_url = _find_cached_library_entry(config, meta.publisher_domain) or CARSI_DS_URL
        raise RuntimeError(
            f"Could not obtain PDF automatically from '{page.url}'. "
            f"If the publisher requires selecting Sichuan University via CARSI/Institutional Login "
            f"for the first time, run `litget open {meta.doi or target_url} --{plan.scu_channel if plan.scu_channel in ('webvpn', 'carsi') else 'carsi'}` "
            f"(library/CARSI reference: {hint_url})."
        )


def _extract_article_html_sections(html_text: str, meta: PaperMetadata) -> list[tuple[str, str]]:
    """Extract clean article body sections from ScienceDirect / Springer / Nature / Wiley HTML."""
    soup = BeautifulSoup(html_text, "lxml")
    body_container = (
        soup.select_one("#body")
        or soup.select_one("div.c-article-body")
        or soup.select_one("article")
        or soup.select_one("main")
    )
    if body_container is None:
        return []

    sections: list[tuple[str, str]] = []
    for sec in body_container.find_all(["section"], recursive=True):
        h = sec.find(["h2", "h3", "h4"], recursive=False)
        if not h:
            continue
        title = " ".join(h.get_text(" ", strip=True).split())
        if not title:
            continue
        paras = [
            " ".join(p.get_text(" ", strip=True).split())
            for p in sec.find_all(["p"], recursive=False)
        ]
        paras = [p for p in paras if p]
        if paras:
            sections.append((title, "\n\n".join(paras)))

    # Fallback: scan headings sequentially if article doesn't wrap paragraphs directly under <section>
    if not sections:
        curr_title = "Full Text"
        curr_paras: list[str] = []
        for el in body_container.find_all(["h2", "h3", "p"]):
            if el.name in ("h2", "h3"):
                if curr_paras:
                    sections.append((curr_title, "\n\n".join(curr_paras)))
                curr_title = " ".join(el.get_text(" ", strip=True).split())
                curr_paras = []
            elif el.name == "p":
                t = " ".join(el.get_text(" ", strip=True).split())
                if len(t) >= 30:
                    curr_paras.append(t)
        if curr_paras:
            sections.append((curr_title, "\n\n".join(curr_paras)))

    total_chars = sum(len(b) for _, b in sections)
    if total_chars < 1800:
        return []
    return sections


async def fetch_institutional_text(
    meta: PaperMetadata,
    plan: AccessPlan,
    md_path: Path,
    pdf_path: Path,
    config: AppConfig,
    *,
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
    headed: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Fetch full text via SCU institutional channel: try authenticated DOM first, else PDF->Markdown."""
    target_url = build_institutional_target_url(meta, plan)
    timeout_ms = int(config.browser_timeout * 1000)

    dom_sections: list[tuple[str, str]] = []
    final_page_url = target_url

    async with open_browser_context(config, headed=headed, require_auth=not headed) as (_, _, page):
        await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        await page.wait_for_timeout(1800)
        await _ensure_no_gate(page, headed=headed)
        final_page_url = page.url
        html_text = await page.content()
        dom_sections = _extract_article_html_sections(html_text, meta)

    if dom_sections:
        md_lines = [f"# {meta.title or 'Article'}", ""]
        if meta.abstract:
            md_lines.extend(["## Abstract", "", meta.abstract, ""])

        terms = [s.strip().lower() for s in (sections_filter or []) if s.strip()]
        filtered = (
            [(t, b) for t, b in dom_sections if any(term in t.lower() for term in terms)]
            if terms
            else dom_sections
        )

        if outline:
            md_lines.extend(["## Outline", ""])
            for t, b in filtered:
                md_lines.append(f"- {t} (~{len(b)} chars)")
            full_md = "\n".join(md_lines).strip() + "\n"
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(full_md, encoding="utf-8")
            return full_md, {
                "source": f"scu_{plan.scu_channel}_html",
                "url": final_page_url,
                "outline": True,
                "section_count": len(filtered),
                "truncated": False,
            }

        for t, b in filtered:
            md_lines.extend([f"## {t}", "", b, ""])
        full_md = "\n".join(md_lines).strip() + "\n"
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(full_md, encoding="utf-8")

        truncated = False
        returned_md = full_md
        if max_chars is not None and len(returned_md) > max_chars:
            returned_md = returned_md[:max_chars].rstrip() + "\n\n...[truncated]\n"
            truncated = True
        return returned_md, {
            "source": f"scu_{plan.scu_channel}_html",
            "url": final_page_url,
            "outline": False,
            "section_count": len(filtered),
            "truncated": truncated,
            "char_count": len(returned_md),
        }

    # Fall back to institutional PDF download + PyMuPDF4LLM Markdown extraction
    pdf_info = await fetch_institutional_pdf(meta, plan, pdf_path, config, headed=headed)
    md_out, md_meta = extract_markdown_from_pdf(
        pdf_path,
        outline=outline,
        sections_filter=sections_filter,
        max_chars=max_chars,
    )
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(md_out, encoding="utf-8")
    md_meta["pdf_path"] = pdf_info["pdf_path"]
    md_meta["source"] = f"{pdf_info['source']}+pdf_markdown"
    return md_out, md_meta
