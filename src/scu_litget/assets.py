"""Figure master-image and supplementary-material probing and selective downloading."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import pymupdf
from bs4 import BeautifulSoup

from .auth import run_with_scu_auth_retry
from .config import AppConfig
from .identifiers import make_safe_slug
from .institutional import (
    EngineFailure,
    build_institutional_target_url,
    ensure_no_gate_browser,
    fetch_institutional_html,
)
from .models import AccessPlan, AssetItem, PaperMetadata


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


async def probe_assets(
    meta: PaperMetadata,
    plan: AccessPlan,
    config: AppConfig,
    *,
    headed: bool = False,
    auto_login: bool | None = None,
) -> list[AssetItem]:
    """Probe figures/supplements from the SCU-authenticated article page (no public fetch)."""

    async def _probe_via_institution() -> list[AssetItem]:
        page_url, html_text = await fetch_institutional_html(meta, plan, config, headed=headed)
        return _extract_dom_assets(page_url, html_text, f"scu_{plan.scu_channel}_html")

    return await run_with_scu_auth_retry(
        _probe_via_institution,
        config,
        headed=headed,
        auto_login=auto_login,
    )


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


def _is_valid_asset_response(status: int, ctype: str, body: bytes) -> bool:
    return status == 200 and len(body) > 256 and "text/html" not in ctype


async def _fetch_selected_in_context(
    context: Any,
    referer_url: str,
    selected: list[AssetItem],
    out_dir: Path,
    timeout_ms: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    downloaded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for item in selected:
        if not item.url:
            failed.append({"name": item.name, "reason": "missing_url"})
            continue
        last_err = "download_failed"
        try:
            resp = await context.request.get(
                item.url,
                headers={"Referer": referer_url},
                timeout=timeout_ms,
            )
            ctype = (resp.headers.get("content-type") or "").lower()
            body = await resp.body()
            if _is_valid_asset_response(resp.status, ctype, body):
                fname = Path(urlparse(resp.url).path).name or item.name
                ext = Path(fname).suffix or _infer_ext(ctype)
                target = out_dir / (make_safe_slug(Path(fname).stem, 60) + ext)
                target.write_bytes(body)
                item.local_path = str(target.resolve())
                item.size_bytes = len(body)
                item.mime_type = ctype or None
                downloaded.append(item.to_dict())
                continue
            last_err = f"status_{resp.status}"
        except Exception as exc:
            last_err = str(exc)
        failed.append({"name": item.name, "url": item.url, "reason": last_err})

    return downloaded, failed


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
    """Selectively download already-probed figures and supplements into `out_dir`."""
    selected = _filter_assets(assets, types=types, names=names)
    out_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    if selected:

        async def _download_via_browser() -> None:
            nonlocal downloaded, failed
            from .browser_auth import open_browser_context

            target_url = build_institutional_target_url(meta, plan)
            timeout_ms = int(config.browser_timeout * 1000)
            async with open_browser_context(config, headed=headed) as (context, page):
                await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(1200)
                await ensure_no_gate_browser(page, headed=headed, config=config)
                downloaded, failed = await _fetch_selected_in_context(
                    context, page.url, selected, out_dir, timeout_ms
                )

        await run_with_scu_auth_retry(
            _download_via_browser,
            config,
            headed=headed,
            auto_login=auto_login,
        )

    pdf_images: list[dict[str, Any]] = []
    if not downloaded and pdf_fallback_path and pdf_fallback_path.is_file():
        extracted = extract_pdf_embedded_images(pdf_fallback_path, out_dir / "pdf_images")
        pdf_images = [e.to_dict() for e in extracted]

    return {
        "output_dir": str(out_dir.resolve()),
        "requested_count": len(selected),
        "downloaded": downloaded,
        "failed": failed,
        "pdf_embedded_images": pdf_images,
    }


async def probe_and_download_assets(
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
    """Probe DOM assets and download matching items inside a single browser session."""
    out_dir.mkdir(parents=True, exist_ok=True)
    probed: list[AssetItem] = []
    selected: list[AssetItem] = []
    downloaded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    async def _probe_and_fetch_once() -> None:
        nonlocal probed, selected, downloaded, failed
        from .browser_auth import open_browser_context

        target_url = build_institutional_target_url(meta, plan)
        timeout_ms = int(config.browser_timeout * 1000)
        async with open_browser_context(config, headed=headed) as (context, page):
            nav_resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            status = getattr(nav_resp, "status", None) if nav_resp is not None else None
            await page.wait_for_timeout(1500)
            await ensure_no_gate_browser(page, headed=headed, config=config, http_status=status)
            if status and status >= 400:
                raise EngineFailure(
                    f"article page returned HTTP {status} at {page.url}",
                    url=page.url,
                    http_status=status,
                )
            html_text = await page.content()
            probed = _extract_dom_assets(page.url, html_text, f"scu_{plan.scu_channel}_html")
            selected = _filter_assets(probed, types=types, names=names)
            if selected:
                downloaded, failed = await _fetch_selected_in_context(
                    context, page.url, selected, out_dir, timeout_ms
                )

    await run_with_scu_auth_retry(
        _probe_and_fetch_once,
        config,
        headed=headed,
        auto_login=auto_login,
    )

    pdf_images: list[dict[str, Any]] = []
    if not downloaded and pdf_fallback_path and pdf_fallback_path.is_file():
        extracted = extract_pdf_embedded_images(pdf_fallback_path, out_dir / "pdf_images")
        pdf_images = [e.to_dict() for e in extracted]

    return {
        "output_dir": str(out_dir.resolve()),
        "probed_total": len(probed),
        "requested_count": len(selected),
        "downloaded": downloaded,
        "failed": failed,
        "pdf_embedded_images": pdf_images,
    }
