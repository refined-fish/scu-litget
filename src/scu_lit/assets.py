"""Figure master-image and supplementary-material probing and selective downloading."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
import httpx
import pymupdf

from .browser_auth import open_browser_context, run_with_scu_auth_retry
from .config import DEFAULT_UA, AppConfig
from .fulltext_oa import fetch_jats_xml, parse_jats_xml
from .identifiers import make_safe_slug
from .institutional import _ensure_no_gate, build_institutional_target_url
from .models import AccessPlan, AssetItem, PaperMetadata
from .webvpn import to_webvpn_url


def _upgrade_publisher_image_url(url: str) -> str:
    """Upgrade known publisher thumbnail image URLs to high-res masters where predictable."""
    low = url.lower()
    # ScienceDirect: gr1.jpg / gr1_sml.jpg -> gr1_lrg.jpg
    if "sciencedirect" in low or "ars.els-cdn.com" in low:
        if re.search(r"-(gr\d+|fx\d+)(?:_sml)?\.(jpg|jpeg|png)$", url, re.IGNORECASE):
            return re.sub(
                r"-(gr\d+|fx\d+)(?:_sml)?\.(jpg|jpeg|png)$",
                r"-\1_lrg.\2",
                url,
                flags=re.IGNORECASE,
            )
    # Springer / Nature: /lw685/ -> /full/
    if "media.springernature.com" in low:
        return re.sub(r"/(?:lw\d+|m685|w\d+)/", "/full/", url)
    return url


def _extract_dom_assets(page_url: str, html_text: str, source_tag: str) -> list[AssetItem]:
    soup = BeautifulSoup(html_text, "lxml")
    assets: list[AssetItem] = []
    seen: set[tuple[str, str]] = set()

    # 1. Figures
    fig_idx = 0
    for fig in soup.find_all("figure"):
        img = fig.find("img")
        if not img:
            continue
        raw_src = img.get("data-lg-src") or img.get("data-src") or img.get("src")
        if not raw_src or str(raw_src).startswith("data:"):
            continue
        full_url = _upgrade_publisher_image_url(urljoin(page_url, str(raw_src).strip()))
        cap_el = fig.find("figcaption")
        caption = " ".join(cap_el.get_text(" ", strip=True).split()) if cap_el else str(img.get("alt") or "")
        fig_idx += 1
        name = Path(urlparse(full_url).path).name or f"figure_{fig_idx}.jpg"
        label = f"Figure {fig_idx}"
        m_lbl = re.match(r"^(Fig\.?\s*\d+|Figure\s*\d+|图\s*\d+)", caption, re.IGNORECASE)
        if m_lbl:
            label = m_lbl.group(1)
        if ("figure", name) not in seen:
            seen.add(("figure", name))
            assets.append(
                AssetItem(
                    kind="figure",
                    name=name,
                    label=label,
                    caption=caption,
                    url=full_url,
                    source=source_tag,
                )
            )

    # 2. Supplementary materials
    sup_idx = 0
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        low_href = href.lower()
        txt = " ".join(a.get_text(" ", strip=True).split())
        low_txt = txt.lower()
        is_supp = (
            any(tok in low_href for tok in ("mmc", "moesm", "suppl", "supinfo", "esm"))
            or any(tok in low_txt for tok in ("supplementary", "supporting information", "appendix", "mmc"))
        )
        if not is_supp:
            continue
        if any(bad in low_href for bad in ("javascript:", "#")):
            continue
        full_url = urljoin(page_url, href)
        name = Path(urlparse(full_url).path).name or f"supplement_{sup_idx + 1}"
        if not re.search(r"\.[a-z0-9]{2,5}$", name, re.IGNORECASE):
            continue
        sup_idx += 1
        if ("supplement", name) not in seen:
            seen.add(("supplement", name))
            assets.append(
                AssetItem(
                    kind="supplement",
                    name=name,
                    label=f"Supplement {sup_idx}",
                    caption=txt,
                    url=full_url,
                    source=source_tag,
                )
            )

    return assets


async def _fetch_pmc_oa_package_info(pmcid: str, config: AppConfig) -> dict[str, str]:
    """Query NCBI PMC OA web service to check available tgz/pdf links for a PMCID."""
    out: dict[str, str] = {}
    try:
        async with httpx.AsyncClient(
            timeout=min(config.http_timeout, 10.0),
            headers={"User-Agent": DEFAULT_UA},
        ) as client:
            resp = await client.get("https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi", params={"id": pmcid})
            if resp.status_code == 200 and "<OA>" in resp.text:
                root = ET.fromstring(resp.text)
                for link in root.findall(".//link"):
                    fmt = (link.get("format") or "").lower()
                    href = link.get("href") or ""
                    if fmt and href:
                        if href.startswith("ftp://ftp.ncbi.nlm.nih.gov/"):
                            href = "https://ftp.ncbi.nlm.nih.gov/" + href[len("ftp://ftp.ncbi.nlm.nih.gov/"):]
                        out[fmt] = href
    except Exception:
        pass
    return out


def extract_pdf_embedded_images(pdf_path: Path, out_dir: Path, *, min_dim: int = 80) -> list[AssetItem]:
    """Extract embedded images from a local PDF file (fallback when publisher HTML assets are unavailable)."""
    if not pdf_path.is_file():
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    items: list[AssetItem] = []
    seen_xrefs: set[int] = set()

    with pymupdf.open(str(pdf_path)) as doc:
        for page_idx, page in enumerate(doc, start=1):
            for img_idx, img_info in enumerate(page.get_images(full=True), start=1):
                xref = int(img_info[0])
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                try:
                    base = doc.extract_image(xref)
                except Exception:
                    continue
                width = int(base.get("width") or 0)
                height = int(base.get("height") or 0)
                if width < min_dim or height < min_dim:
                    continue
                ext = str(base.get("ext") or "png").lower()
                img_bytes = base.get("image")
                if not isinstance(img_bytes, (bytes, bytearray)):
                    continue
                name = f"page{page_idx:02d}_img{img_idx:02d}_xref{xref}.{ext}"
                target = out_dir / name
                target.write_bytes(img_bytes)
                items.append(
                    AssetItem(
                        kind="pdf_embedded_image",
                        name=name,
                        label=f"Page {page_idx} Image {img_idx} ({width}x{height})",
                        local_path=str(target.resolve()),
                        mime_type=f"image/{ext}",
                        size_bytes=len(img_bytes),
                        source="pdf_embedded",
                    )
                )
    return items


def _merge_assets(primary: list[AssetItem], secondary: list[AssetItem]) -> list[AssetItem]:
    """Merge asset lists preferring primary URLs while preserving rich captions from secondary."""
    merged: list[AssetItem] = []
    by_stem: dict[tuple[str, str], AssetItem] = {}

    for item in primary:
        stem = Path(item.name).stem.lower()
        key = (item.kind, stem)
        by_stem[key] = item
        merged.append(item)

    for item in secondary:
        stem = Path(item.name).stem.lower()
        key = (item.kind, stem)
        if key in by_stem:
            existing = by_stem[key]
            if not existing.caption and item.caption:
                existing.caption = item.caption
            if not existing.label and item.label:
                existing.label = item.label
        else:
            by_stem[key] = item
            merged.append(item)
    return merged


async def probe_assets(
    meta: PaperMetadata,
    plan: AccessPlan,
    config: AppConfig,
    *,
    use_institution: bool = False,
    headed: bool = False,
    auto_login: bool | None = None,
) -> list[AssetItem]:
    """Probe available figures and supplementary materials without downloading large binaries."""
    jats_assets: list[AssetItem] = []
    pub_assets: list[AssetItem] = []

    # 1. PMC / Europe PMC JATS XML
    if meta.pmcid:
        try:
            xml_text, _ = await fetch_jats_xml(meta.pmcid, config)
            parsed = parse_jats_xml(xml_text, meta.pmcid)
            jats_assets.extend(parsed.assets)
        except Exception:
            pass

    # 2. Public publisher landing page HTML (often exposes higher-res masters & direct CDN URLs)
    if meta.landing_url and not use_institution and (meta.is_oa or not jats_assets):
        try:
            async with httpx.AsyncClient(
                timeout=config.http_timeout,
                follow_redirects=True,
                headers={"User-Agent": DEFAULT_UA},
            ) as client:
                r = await client.get(meta.landing_url)
                if r.status_code == 200 and "<html" in r.text[:4000].lower():
                    pub_assets.extend(_extract_dom_assets(str(r.url), r.text, "public_html"))
        except httpx.HTTPError:
            pass

    assets = _merge_assets(pub_assets, jats_assets) if pub_assets else jats_assets

    # 3. Institutional browser DOM probe when requested or when public probe is empty & SCU auth exists
    effective_auto = config.auto_login if auto_login is None else auto_login
    if (use_institution or (not assets and not meta.is_oa)) and (
        headed or use_institution or effective_auto or config.storage_state_path.is_file()
    ):
        target_url = build_institutional_target_url(meta, plan)
        timeout_ms = int(config.browser_timeout * 1000)

        async def _probe_via_institution() -> list[AssetItem]:
            async with open_browser_context(config, headed=headed, require_auth=not headed) as (_, _, page):
                await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(1800)
                await _ensure_no_gate(page, headed=headed)
                html_text = await page.content()
                return _extract_dom_assets(page.url, html_text, f"scu_{plan.scu_channel}_html")

        dom_assets = await run_with_scu_auth_retry(
            _probe_via_institution,
            config,
            headed=headed,
            auto_login=auto_login,
        )
        if dom_assets:
            assets = _merge_assets(dom_assets, assets)

    return assets


def _filter_assets(
    assets: list[AssetItem],
    *,
    types: list[str] | None = None,
    names: list[str] | None = None,
) -> list[AssetItem]:
    type_map = {"figures": "figure", "figure": "figure", "supplements": "supplement", "supplement": "supplement"}
    allowed_kinds = {type_map.get(t.strip().lower(), t.strip().lower()) for t in (types or []) if t.strip()}
    name_terms = [n.strip().lower() for n in (names or []) if n.strip()]

    filtered: list[AssetItem] = []
    for item in assets:
        if allowed_kinds and item.kind.lower() not in allowed_kinds:
            continue
        if name_terms:
            hay = f"{item.name} {item.label}".lower()
            if not any(nt in hay for nt in name_terms):
                continue
        filtered.append(item)
    return filtered


def _infer_ext(mime_type: str | None) -> str:
    low = (mime_type or "").lower()
    if "jpeg" in low or "jpg" in low:
        return ".jpg"
    if "png" in low:
        return ".png"
    if "gif" in low:
        return ".gif"
    if "tiff" in low:
        return ".tif"
    if "pdf" in low:
        return ".pdf"
    if "wordprocessingml" in low:
        return ".docx"
    if "spreadsheetml" in low:
        return ".xlsx"
    return ""


async def download_assets(
    assets: list[AssetItem],
    out_dir: Path,
    meta: PaperMetadata,
    plan: AccessPlan,
    config: AppConfig,
    *,
    types: list[str] | None = None,
    names: list[str] | None = None,
    headed: bool = False,
    auto_login: bool | None = None,
    pdf_fallback_path: Path | None = None,
) -> dict[str, Any]:
    """Selectively download probed figures and supplements into `out_dir`."""
    selected = _filter_assets(assets, types=types, names=names)
    out_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    needs_browser = any(a.source.startswith("scu_") for a in selected)

    if selected and not needs_browser:
        async with httpx.AsyncClient(
            timeout=config.http_timeout,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_UA},
        ) as client:
            for item in selected:
                if not item.url:
                    failed.append({"name": item.name, "reason": "missing_url"})
                    continue
                urls_to_try = [item.url]
                if not Path(urlparse(item.url).path).suffix:
                    urls_to_try.extend([f"{item.url}.jpg", f"{item.url}.png", f"{item.url}.gif"])
                if meta.pmcid and "pmc.ncbi.nlm.nih.gov/articles/instance/" in item.url:
                    fname_tail = Path(urlparse(item.url).path).name
                    if fname_tail:
                        urls_to_try.append(f"https://europepmc.org/articles/{meta.pmcid}/bin/{fname_tail}")

                ok_item = False
                for u in urls_to_try:
                    try:
                        r = await client.get(u)
                        ctype = (r.headers.get("content-type") or "").lower()
                        if r.status_code == 200 and len(r.content) > 256 and "text/html" not in ctype:
                            fname = Path(urlparse(str(r.url)).path).name or item.name
                            ext = Path(fname).suffix or _infer_ext(ctype)
                            safe_name = make_safe_slug(Path(fname).stem, 60) + ext
                            target = out_dir / safe_name
                            target.write_bytes(r.content)
                            item.local_path = str(target.resolve())
                            item.size_bytes = len(r.content)
                            item.mime_type = ctype or None
                            downloaded.append(item.to_dict())
                            ok_item = True
                            break
                    except httpx.HTTPError:
                        continue
                if not ok_item:
                    failed.append({"name": item.name, "url": item.url, "reason": "http_download_failed"})

    elif selected and needs_browser:
        timeout_ms = int(config.browser_timeout * 1000)

        async def _download_via_institution() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            local_downloaded: list[dict[str, Any]] = []
            local_failed: list[dict[str, Any]] = []
            async with open_browser_context(config, headed=headed, require_auth=not headed) as (_, context, page):
                # Visit article page first so cookies/Referer are warm
                target_url = build_institutional_target_url(meta, plan)
                await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(1200)
                await _ensure_no_gate(page, headed=headed)

                for item in selected:
                    if not item.url:
                        local_failed.append({"name": item.name, "reason": "missing_url"})
                        continue
                    urls_to_try = [to_webvpn_url(item.url)] if plan.scu_channel == "webvpn" else [item.url]
                    if item.url not in urls_to_try:
                        urls_to_try.append(item.url)

                    ok_item = False
                    last_err = "download_failed"
                    for req_url in urls_to_try:
                        try:
                            resp = await context.request.get(
                                req_url,
                                headers={"Referer": page.url},
                                timeout=timeout_ms,
                            )
                            ctype = (resp.headers.get("content-type") or "").lower()
                            body = await resp.body()
                            if resp.status == 200 and len(body) > 256 and "text/html" not in ctype:
                                fname = Path(urlparse(resp.url).path).name or item.name
                                ext = Path(fname).suffix or _infer_ext(ctype)
                                safe_name = make_safe_slug(Path(fname).stem, 60) + ext
                                target = out_dir / safe_name
                                target.write_bytes(body)
                                item.local_path = str(target.resolve())
                                item.size_bytes = len(body)
                                item.mime_type = ctype or None
                                local_downloaded.append(item.to_dict())
                                ok_item = True
                                break
                            last_err = f"status_{resp.status}"
                        except Exception as exc:
                            last_err = str(exc)
                    if not ok_item:
                        local_failed.append({"name": item.name, "url": urls_to_try[0], "reason": last_err})
            return local_downloaded, local_failed

        downloaded, failed = await run_with_scu_auth_retry(
            _download_via_institution,
            config,
            headed=headed,
            auto_login=auto_login,
        )

    # If web assets failed or none existed, and we have a local PDF, offer PDF embedded image extraction
    pdf_images: list[dict[str, Any]] = []
    if not downloaded and pdf_fallback_path and pdf_fallback_path.is_file():
        extracted = extract_pdf_embedded_images(pdf_fallback_path, out_dir / "pdf_images")
        pdf_images = [e.to_dict() for e in extracted]

    pmc_oa_links: dict[str, str] = {}
    if meta.pmcid and failed:
        pmc_oa_links = await _fetch_pmc_oa_package_info(meta.pmcid, config)

    return {
        "output_dir": str(out_dir.resolve()),
        "requested_count": len(selected),
        "downloaded": downloaded,
        "failed": failed,
        "pdf_embedded_images": pdf_images,
        "pmc_oa_packages": pmc_oa_links,
    }
