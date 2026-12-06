"""SCU institutional PDF / full-text / HTML acquisition via WebVPN and CARSI.

All page work is executed by CloakBrowser 0.6.5 (through Playwright 1.62). Retrieval never falls
back to a separate HTTP engine or an external challenge-solver service.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup

from .carsi import (
    bind_carsi_session,
    build_carsi_wayfless_url,
    clear_carsi_domain_bound,
    is_carsi_domain_bound,
)
from .config import CARSI_DS_URL, AppConfig
from .errors import FetchFailedError, HumanVerificationRequiredError, ScuAuthRequiredError
from .models import AccessPlan, PaperMetadata
from .pdf import (
    extract_raw_markdown_from_pdf,
    render_pdf_markdown_view,
    validate_pdf_bytes,
    validate_pdf_file,
)
from .session_store import load_site_list_cache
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

_META_REFRESH_RE = re.compile(
    r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]*content=["'][^"']*url=([^"'>]+)""", re.IGNORECASE
)
_JS_LOCATION_RE = re.compile(
    r"""(?:window\.|document\.|top\.)?location(?:\.href)?\s*(?:=|\.replace\(|\.assign\()\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_JSON_PDF_URL_RE = re.compile(r'"pdfUrl"\s*:\s*"([^"]+)"')


class EngineFailure(FetchFailedError):
    """The browser could not complete the step (not an auth or human-verification problem)."""


# --------------------------------------------------------------------------- routing


def _upgrade_http_if_known(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() == "http" and (parsed.hostname or "").lower() in _HTTPS_UPGRADE_PUBLISHERS:
        return url.replace("http://", "https://", 1)
    return url


def build_institutional_target_url(meta: PaperMetadata, plan: AccessPlan) -> str:
    """Determine the best target URL for SCU institutional retrieval (WebVPN, then CARSI/original)."""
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
    low_dom = domain.lower()
    keywords = [p for p in low_dom.split(".") if p not in ("www", "com", "org", "edu", "cn", "net")]
    for site in load_site_list_cache(config):
        name = str(site.get("name") or "").lower()
        url = str(site.get("url") or "")
        if low_dom in url.lower() or any(kw and len(kw) >= 4 and kw in name for kw in keywords):
            return url
    return None


def _manual_hint(config: AppConfig, meta: PaperMetadata, plan: AccessPlan, target_url: str) -> str:
    hint_url = _find_cached_library_entry(config, meta.publisher_domain) or CARSI_DS_URL
    channel = plan.scu_channel if plan.scu_channel in ("webvpn", "carsi") else "carsi"
    return (
        f"If the publisher requires selecting Sichuan University via CARSI/Institutional Login for the first "
        f"time, run `scu-litget open {meta.doi or target_url} --{channel}` on a machine with a desktop browser "
        f"(library/CARSI reference: {hint_url})."
    )


# --------------------------------------------------------------------------- shared parsing


def _candidate_pdf_urls_from_page(page_url: str, html_text: str, meta: PaperMetadata) -> list[str]:
    soup = BeautifulSoup(html_text, "lxml")
    candidates: list[str] = []

    for meta_tag in soup.find_all("meta", attrs={"name": re.compile(r"^citation_pdf_url$", re.IGNORECASE)}):
        if meta_tag.get("content"):
            candidates.append(urljoin(page_url, str(meta_tag["content"]).strip()))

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
    if "nature.com" in low_url or "nature-com" in low_url:
        art_m = re.search(r"(/articles/[A-Za-z0-9._-]+)", parsed.path)
        if art_m:
            candidates.append(f"{origin}{art_m.group(1)}.pdf")
    if "wiley" in low_url and meta.doi:
        candidates.append(f"{origin}/doi/pdfdirect/{quote(meta.doi, safe='/')}?download=true")
    if ("tandfonline" in low_url or "sagepub" in low_url) and meta.doi:
        candidates.append(f"{origin}/doi/pdf/{quote(meta.doi, safe='/')}?download=true")
    if ("pubs.acs.org" in low_url or "pubs-acs-org" in low_url) and meta.doi:
        candidates.append(f"{origin}/doi/pdf/{quote(meta.doi, safe='/')}")

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True).lower()
        low_href = href.lower()
        if any(tok in low_href for tok in ("pdfft", "pdfdirect", "/content/pdf/", ".pdf")) or (
            "pdf" in txt and ("download" in txt or "view" in txt or "下载" in txt)
        ):
            candidates.append(urljoin(page_url, href))

    return _unique_http(candidates)


def _html_redirect_targets(page_url: str, html_text: str) -> list[str]:
    """Next-hop URLs from interstitial pages (meta refresh, JS location, embedded PDF viewers)."""
    head = html_text[:200000]
    out = [urljoin(page_url, m.group(1).strip()) for m in _META_REFRESH_RE.finditer(head)]
    out += [urljoin(page_url, m.group(1).strip()) for m in _JS_LOCATION_RE.finditer(head)]
    out += [urljoin(page_url, m.group(1).replace("\\/", "/").strip()) for m in _JSON_PDF_URL_RE.finditer(head)]
    soup = BeautifulSoup(head, "lxml")
    for tag, attr in (("iframe", "src"), ("embed", "src"), ("object", "data")):
        for el in soup.find_all(tag):
            if el.get(attr):
                out.append(urljoin(page_url, str(el[attr]).strip()))
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if ".pdf" in href.lower() or "pdf" in a.get_text(" ", strip=True).lower():
            out.append(urljoin(page_url, href))
    return _unique_http(out)


def _unique_http(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for u in urls:
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            unique.append(u)
    return unique


def _source_name(channel: str, suffix: str) -> str:
    return f"scu_{channel}_{suffix}"


def _pdf_result(dest_path: Path, data: bytes, url: str, source: str, pages: int) -> dict[str, Any]:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(data)
    return {
        "pdf_path": str(dest_path.resolve()),
        "url": url,
        "page_count": pages,
        "size_bytes": len(data),
        "source": source,
    }


# --------------------------------------------------------------------------- browser engine


async def ensure_no_gate_browser(
    page: Any,
    *,
    headed: bool,
    config: AppConfig,
    http_status: int | None = None,
    wait_human_sec: float = 120.0,
) -> None:
    """Wait for JS challenges, then fall back to a human in headed mode."""
    from .browser_auth import detect_challenge_gate

    gate = await detect_challenge_gate(page)
    if not gate:
        return

    # Only poll headless auto-pass on active JS challenges, not static WAF block pages.
    if (
        gate["kind"] == "human_verification_required"
        and gate["reason"] != "cloudflare_waf_block"
        and config.challenge_wait_sec > 0
    ):
        deadline = asyncio.get_running_loop().time() + config.challenge_wait_sec
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(1.5)
            gate = await detect_challenge_gate(page)
            if not gate:
                return
            if gate["kind"] != "human_verification_required":
                break

    if headed:
        deadline = asyncio.get_running_loop().time() + wait_human_sec
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(1.5)
            gate = await detect_challenge_gate(page)
            if not gate:
                return
    if gate["kind"] == "scu_auth_required":
        raise ScuAuthRequiredError(gate["message"])
    raise HumanVerificationRequiredError(
        gate["message"],
        url=page.url,
        reason=gate["reason"],
        http_status=http_status,
    )


async def _find_and_click_pdf_button(page: Any, dest_path: Path, timeout_ms: int, source: str) -> dict[str, Any] | None:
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
                    "source": source,
                }
            dest_path.unlink(missing_ok=True)
        except Exception:
            continue
    return None


async def navigate_institutional_target(
    page: Any,
    meta: PaperMetadata,
    plan: AccessPlan,
    config: AppConfig,
    *,
    headed: bool = False,
    force_carsi_bind: bool = False,
) -> tuple[str, int | None, bool]:
    """Navigate to `target_url`, performing automatic CARSI WAYFless binding when needed.

    Returns `(target_url, last_http_status, used_prebound_carsi)`.
    """
    target_url = build_institutional_target_url(meta, plan)
    wayfless_url = plan.carsi_sso_url or (
        build_carsi_wayfless_url(target_url) if plan.scu_channel == "carsi" else None
    )
    target_host = (urlparse(target_url).hostname or "").lower()

    if plan.scu_channel == "carsi" and wayfless_url:
        already_bound = is_carsi_domain_bound(config, target_host)
        if force_carsi_bind or not already_bound:
            status = await bind_carsi_session(
                page, wayfless_url, target_url, config, headed=headed
            )
            return target_url, status, False
        nav_resp = await page.goto(
            target_url,
            wait_until="domcontentloaded",
            timeout=int(config.browser_timeout * 1000),
        )
        status = getattr(nav_resp, "status", None) if nav_resp is not None else None
        await page.wait_for_timeout(1500)
        await ensure_no_gate_browser(page, headed=headed, config=config, http_status=status)
        return target_url, status, True

    nav_resp = await page.goto(
        target_url,
        wait_until="domcontentloaded",
        timeout=int(config.browser_timeout * 1000),
    )
    status = getattr(nav_resp, "status", None) if nav_resp is not None else None
    await page.wait_for_timeout(1500)
    await ensure_no_gate_browser(page, headed=headed, config=config, http_status=status)
    return target_url, status, False


async def _browser_fetch_pdf(
    meta: PaperMetadata, plan: AccessPlan, dest_path: Path, config: AppConfig, *, headed: bool
) -> dict[str, Any]:
    from .browser_auth import open_browser_context

    timeout_ms = int(config.browser_timeout * 1000)
    channel = plan.scu_channel
    captured: list[tuple[str, bytes]] = []

    async def _on_response(resp: Any) -> None:
        try:
            ctype = (resp.headers.get("content-type") or "").lower()
            if resp.status == 200 and ("application/pdf" in ctype or resp.url.lower().endswith(".pdf")):
                body = await resp.body()
                if validate_pdf_bytes(body)[0]:
                    captured.append((resp.url, body))
        except Exception:
            pass

    def _from_capture(tag: str) -> dict[str, Any]:
        src_url, data = captured[-1]
        return _pdf_result(dest_path, data, src_url, _source_name(channel, tag), validate_pdf_bytes(data)[1])

    async def _attempt_pdf_extraction(context: Any, page: Any, last_status: int | None) -> tuple[dict[str, Any] | None, int | None]:
        if captured:
            return _from_capture("intercept"), last_status

        pdf_urls = _candidate_pdf_urls_from_page(page.url, await page.content(), meta)

        # 1. Direct fetch inside the authenticated browser context (following HTML interstitial hops if needed)
        for pdf_url in pdf_urls:
            try:
                api_resp = await context.request.get(
                    pdf_url,
                    headers={"Referer": page.url, "Accept": "application/pdf,*/*;q=0.8"},
                    timeout=timeout_ms,
                )
                last_status = api_resp.status
                if api_resp.status == 200:
                    data = await api_resp.body()
                    ok, pages, _ = validate_pdf_bytes(data)
                    if ok:
                        return _pdf_result(dest_path, data, api_resp.url, _source_name(channel, "request"), pages), last_status
                    ctype = (api_resp.headers.get("content-type") or "").lower()
                    if "html" in ctype:
                        hop_html = data.decode("utf-8", errors="replace")
                        for hop_url in _html_redirect_targets(api_resp.url, hop_html)[:4]:
                            hop_resp = await context.request.get(
                                hop_url,
                                headers={"Referer": api_resp.url, "Accept": "application/pdf,*/*;q=0.8"},
                                timeout=timeout_ms,
                            )
                            if hop_resp.status == 200:
                                hop_data = await hop_resp.body()
                                hop_ok, hop_pages, _ = validate_pdf_bytes(hop_data)
                                if hop_ok:
                                    return (
                                        _pdf_result(
                                            dest_path, hop_data, hop_resp.url, _source_name(channel, "request_hop"), hop_pages
                                        ),
                                        last_status,
                                    )
            except Exception:
                continue

        # 2. Click download triggers (handles signed redirect chains)
        dl_res = await _find_and_click_pdf_button(page, dest_path, timeout_ms, _source_name(channel, "download"))
        if dl_res:
            return dl_res, last_status

        # 3. Navigate to candidate PDF URLs (browser PDF viewer / intermediate viewer / download)
        for pdf_url in pdf_urls[:3]:
            try:
                async with page.expect_download(timeout=min(timeout_ms, 15000)) as dl_info:
                    step_resp = await page.goto(pdf_url, wait_until="commit", timeout=min(timeout_ms, 15000))
                    if step_resp is not None and getattr(step_resp, "status", None):
                        last_status = step_resp.status
                dl = await dl_info.value
                await dl.save_as(str(dest_path))
                ok, pages, _ = validate_pdf_file(dest_path)
                if ok:
                    return {
                        "pdf_path": str(dest_path.resolve()),
                        "url": dl.url,
                        "page_count": pages,
                        "size_bytes": dest_path.stat().st_size,
                        "source": _source_name(channel, "nav_download"),
                    }, last_status
                dest_path.unlink(missing_ok=True)
            except Exception:
                await ensure_no_gate_browser(page, headed=headed, config=config, http_status=last_status)
                if captured:
                    return _from_capture("nav_intercept"), last_status
                try:
                    inter_html = await page.content()
                except Exception:
                    inter_html = ""
                for hop_url in _html_redirect_targets(page.url, inter_html)[:3]:
                    try:
                        hop_resp = await context.request.get(
                            hop_url,
                            headers={"Referer": page.url, "Accept": "application/pdf,*/*;q=0.8"},
                            timeout=min(timeout_ms, 20000),
                        )
                        if hop_resp.status == 200:
                            hop_data = await hop_resp.body()
                            hop_ok, hop_pages, _ = validate_pdf_bytes(hop_data)
                            if hop_ok:
                                return (
                                    _pdf_result(
                                        dest_path, hop_data, hop_resp.url, _source_name(channel, "nav_hop"), hop_pages
                                    ),
                                    last_status,
                                )
                    except Exception:
                        continue
        return None, last_status

    async with open_browser_context(config, headed=headed) as (context, page):
        page.on("response", _on_response)
        target_url, last_status, used_prebound = await navigate_institutional_target(
            page, meta, plan, config, headed=headed
        )
        found, last_status = await _attempt_pdf_extraction(context, page, last_status)
        if found is not None:
            return found

        # If a previously bound CARSI publisher cookie expired early, re-bind once via WAYFless and retry.
        if used_prebound:
            clear_carsi_domain_bound(config, urlparse(target_url).hostname)
            _, last_status, _ = await navigate_institutional_target(
                page, meta, plan, config, headed=headed, force_carsi_bind=True
            )
            found, last_status = await _attempt_pdf_extraction(context, page, last_status)
            if found is not None:
                return found

        raise EngineFailure(
            f"no downloadable PDF found from {page.url} (HTTP {last_status})",
            url=page.url,
            http_status=last_status,
        )


async def _browser_fetch_html(
    meta: PaperMetadata, plan: AccessPlan, config: AppConfig, *, headed: bool
) -> tuple[str, str]:
    from .browser_auth import open_browser_context

    async with open_browser_context(config, headed=headed) as (_, page):
        target_url, status, used_prebound = await navigate_institutional_target(
            page, meta, plan, config, headed=headed
        )
        await page.wait_for_timeout(300)
        if status and status >= 400 and not used_prebound:
            raise EngineFailure(
                f"article page returned HTTP {status} at {page.url}",
                url=page.url,
                http_status=status,
            )
        html_text = await page.content()
        if used_prebound and not _extract_article_html_sections(html_text, meta):
            clear_carsi_domain_bound(config, urlparse(target_url).hostname)
            _, status, _ = await navigate_institutional_target(
                page, meta, plan, config, headed=headed, force_carsi_bind=True
            )
            if status and status >= 400:
                raise EngineFailure(
                    f"article page returned HTTP {status} at {page.url}",
                    url=page.url,
                    http_status=status,
                )
            html_text = await page.content()
        return page.url, html_text


# --------------------------------------------------------------------------- public API


async def fetch_institutional_pdf(
    meta: PaperMetadata,
    plan: AccessPlan,
    dest_path: Path,
    config: AppConfig,
    *,
    headed: bool = False,
) -> dict[str, Any]:
    """Download a paywalled paper PDF via the SCU WebVPN / CARSI session."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return await _browser_fetch_pdf(meta, plan, dest_path, config, headed=headed)
    except EngineFailure as exc:
        target = build_institutional_target_url(meta, plan)
        raise EngineFailure(
            f"{exc} {_manual_hint(config, meta, plan, target)}",
            url=exc.url or target,
            http_status=exc.http_status,
            challenge_type=exc.challenge_type,
            browser=exc.browser,
        ) from None


async def fetch_institutional_html(
    meta: PaperMetadata, plan: AccessPlan, config: AppConfig, *, headed: bool = False
) -> tuple[str, str]:
    """Return (final_url, html) of the article landing page through the SCU channel."""
    return await _browser_fetch_html(meta, plan, config, headed=headed)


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
            for p in sec.find_all("p")
            if p.find_parent("section") is sec and not p.find_parent(["figure", "table", "aside"])
        ]
        paras = [p for p in paras if p]
        if paras:
            sections.append((title, "\n\n".join(paras)))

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

    if sum(len(b) for _, b in sections) < 1800:
        return []
    return sections


_FULL_MD_MARKER_RE = re.compile(
    r"^<!--\s*scu-litget:full-markdown\s+source=(\S+?)(?:\s+pages=(\d+))?\s*-->\s*$",
    re.MULTILINE,
)


def _matches_html_section(sec_title: str, terms: list[str]) -> bool:
    low_t = sec_title.lower()
    if any(term in low_t for term in terms):
        return True
    # Nature/Springer labels the opening body section "Main" instead of "Introduction".
    if low_t == "main" and any("intro" in term or term == "main" for term in terms):
        return True
    return False


def _render_html_sections_view(
    doc_title: str,
    sections: list[tuple[str, str]],
    *,
    source: str,
    url: str = "",
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
    cached: bool = False,
) -> tuple[str, dict[str, Any]]:
    terms = [s.strip().lower() for s in (sections_filter or []) if s.strip()]
    filtered = [(t, b) for t, b in sections if _matches_html_section(t, terms)] if terms else sections
    md_lines = [f"# {doc_title or 'Article'}", ""]

    if outline:
        out_sections = [(t, b) for t, b in filtered]
        md_lines.extend(["## Outline", ""])
        md_lines.extend(f"- {t} (~{len(b)} chars)" for t, b in out_sections)
        full_md = "\n".join(md_lines).strip() + "\n"
        meta_out: dict[str, Any] = {
            "source": source,
            "outline": True,
            "section_count": len(out_sections),
            "truncated": False,
        }
        if url:
            meta_out["url"] = url
        if cached:
            meta_out["cached"] = True
        return full_md, meta_out

    for t, b in filtered:
        md_lines.extend([f"## {t}", "", b, ""])
    full_md = "\n".join(md_lines).strip() + "\n"
    returned_md, truncated = full_md, False
    if max_chars is not None and len(returned_md) > max_chars:
        returned_md = returned_md[:max_chars].rstrip() + "\n\n...[truncated]\n"
        truncated = True
    meta_out = {
        "source": source,
        "outline": False,
        "section_count": len(filtered),
        "truncated": truncated,
        "char_count": len(returned_md),
    }
    if url:
        meta_out["url"] = url
    if cached:
        meta_out["cached"] = True
    return returned_md, meta_out


def _parse_cached_html_sections(body_md: str, fallback_title: str) -> tuple[str, list[tuple[str, str]]]:
    doc_title = fallback_title or "Article"
    sections: list[tuple[str, str]] = []
    curr_sec: str | None = None
    curr_lines: list[str] = []

    for line in body_md.splitlines():
        if line.startswith("# ") and curr_sec is None and not sections:
            doc_title = line[2:].strip() or doc_title
            continue
        if line.startswith("## "):
            if curr_sec is not None:
                sec_body = "\n".join(curr_lines).strip()
                if sec_body:
                    sections.append((curr_sec, sec_body))
            curr_sec = line[3:].strip()
            curr_lines = []
        elif curr_sec is not None:
            curr_lines.append(line)

    if curr_sec is not None:
        sec_body = "\n".join(curr_lines).strip()
        if sec_body:
            sections.append((curr_sec, sec_body))
    return doc_title, sections


def load_cached_markdown_view(
    md_path: Path,
    pdf_path: Path | None,
    *,
    fallback_title: str = "",
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Return a rendered view from a verified full-text Markdown cache on disk, or None."""
    if not md_path.is_file():
        return None
    try:
        raw_text = md_path.read_text(encoding="utf-8")
    except OSError:
        return None

    m = _FULL_MD_MARKER_RE.search(raw_text)
    if not m:
        return None
    source = m.group(1)
    pages = int(m.group(2)) if m.group(2) else 0
    clean_body = _FULL_MD_MARKER_RE.sub("", raw_text).strip()
    if len(clean_body) < 200:
        return None

    if source == "pdf_markdown" or source.endswith("+pdf_markdown"):
        md_out, md_meta = render_pdf_markdown_view(
            clean_body,
            total_pages=pages,
            outline=outline,
            sections_filter=sections_filter,
            max_chars=max_chars,
        )
        md_meta["source"] = source
        md_meta["cached"] = True
        if pdf_path is not None and pdf_path.is_file():
            md_meta["pdf_path"] = str(pdf_path.resolve())
        return md_out, md_meta

    doc_title, sections = _parse_cached_html_sections(clean_body, fallback_title)
    if not sections:
        return None
    # Match original HTML outline behavior where synthesized metadata Abstract was omitted in outline mode.
    return _render_html_sections_view(
        doc_title,
        sections,
        source=source,
        outline=outline,
        sections_filter=sections_filter,
        max_chars=max_chars,
        cached=True,
    )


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
    """Fetch full text via the SCU channel: cached full Markdown first, else HTML -> PDF -> Markdown."""
    cached = load_cached_markdown_view(
        md_path,
        pdf_path,
        fallback_title=meta.title,
        outline=outline,
        sections_filter=sections_filter,
        max_chars=max_chars,
    )
    if cached is not None:
        return cached

    dom_sections: list[tuple[str, str]] = []
    final_page_url = ""
    try:
        final_page_url, html_text = await fetch_institutional_html(meta, plan, config, headed=headed)
        dom_sections = _extract_article_html_sections(html_text, meta)
    except EngineFailure:
        dom_sections = []

    if dom_sections:
        html_source = _source_name(plan.scu_channel, "html")
        has_dom_abstract = any(t.strip().lower() == "abstract" for t, _ in dom_sections)
        full_sections = list(dom_sections)
        if meta.abstract and not has_dom_abstract:
            full_sections.insert(0, ("Abstract", meta.abstract))

        doc_title = meta.title or "Article"
        disk_lines = [
            f"# {doc_title}",
            "",
            f"<!-- scu-litget:full-markdown source={html_source} -->",
            "",
        ]
        for t, b in full_sections:
            disk_lines.extend([f"## {t}", "", b, ""])
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("\n".join(disk_lines).strip() + "\n", encoding="utf-8")

        return _render_html_sections_view(
            doc_title,
            full_sections,
            source=html_source,
            url=final_page_url,
            outline=outline,
            sections_filter=sections_filter,
            max_chars=max_chars,
        )

    ok_pdf, pages_pdf, _ = validate_pdf_file(pdf_path)
    if ok_pdf:
        pdf_info: dict[str, Any] = {
            "pdf_path": str(pdf_path.resolve()),
            "page_count": pages_pdf,
            "source": "local_cache",
        }
    else:
        pdf_info = await fetch_institutional_pdf(meta, plan, pdf_path, config, headed=headed)

    raw_md, total_pages = extract_raw_markdown_from_pdf(pdf_path)
    pdf_md_source = f"{pdf_info['source']}+pdf_markdown"
    if raw_md:
        md_path.parent.mkdir(parents=True, exist_ok=True)
        disk_pdf_md = f"<!-- scu-litget:full-markdown source={pdf_md_source} pages={total_pages} -->\n\n{raw_md}\n"
        md_path.write_text(disk_pdf_md, encoding="utf-8")

    md_out, md_meta = render_pdf_markdown_view(
        raw_md,
        total_pages=total_pages,
        outline=outline,
        sections_filter=sections_filter,
        max_chars=max_chars,
    )
    md_meta["pdf_path"] = pdf_info["pdf_path"]
    md_meta["source"] = pdf_md_source
    return md_out, md_meta
