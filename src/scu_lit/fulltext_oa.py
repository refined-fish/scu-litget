"""Tier 1 open-access structured full-text retrieval (PMC / Europe PMC JATS XML & arXiv HTML)."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx
from lxml import etree

from .config import DEFAULT_UA, AppConfig
from .models import AssetItem

_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"


@dataclass(slots=True)
class JatsSection:
    title: str
    level: int
    paragraphs: list[str] = field(default_factory=list)
    tables_md: list[str] = field(default_factory=list)
    subsections: list[JatsSection] = field(default_factory=list)

    def own_char_count(self) -> int:
        return sum(len(p) for p in self.paragraphs) + sum(len(t) for t in self.tables_md)

    def total_char_count(self) -> int:
        return self.own_char_count() + sum(s.total_char_count() for s in self.subsections)


@dataclass(slots=True)
class ParsedJatsArticle:
    pmcid: str
    title: str = ""
    abstract: str = ""
    sections: list[JatsSection] = field(default_factory=list)
    back_sections: list[JatsSection] = field(default_factory=list)
    assets: list[AssetItem] = field(default_factory=list)
    source: str = "jats_xml"


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _itertext_clean(el: etree._Element | None) -> str:
    if el is None:
        return ""
    txt = "".join(el.itertext())
    return " ".join(txt.split()).strip()


def _parse_table_wrap(tw: etree._Element) -> str:
    label = _itertext_clean(tw.find("./label"))
    caption_el = tw.find("./caption")
    caption = _itertext_clean(caption_el)

    rows_md: list[list[str]] = []
    header_row_count = 0

    table = tw.find(".//table")
    if table is not None:
        thead = table.find("./thead")
        if thead is not None:
            for tr in thead.findall("./tr"):
                cells = [_itertext_clean(c).replace("|", "\\|") for c in tr if _local_name(c.tag) in ("th", "td")]
                if cells:
                    rows_md.append(cells)
                    header_row_count += 1

        tbody = table.find("./tbody")
        body_trs = tbody.findall("./tr") if tbody is not None else [
            tr for tr in table.findall("./tr")
        ]
        for tr in body_trs:
            cells = [_itertext_clean(c).replace("|", "\\|") for c in tr if _local_name(c.tag) in ("th", "td")]
            if cells:
                rows_md.append(cells)

    lines: list[str] = []
    heading = " - ".join(p for p in [label, caption] if p)
    if heading:
        lines.append(f"**{heading}**")

    if rows_md:
        col_count = max(len(r) for r in rows_md)
        norm_rows = [r + [""] * (col_count - len(r)) for r in rows_md]
        if header_row_count == 0:
            header = norm_rows[0]
            body = norm_rows[1:]
        else:
            header = norm_rows[0]
            body = norm_rows[1:]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("| " + " | ".join(["---"] * col_count) + " |")
        for r in body:
            lines.append("| " + " | ".join(r) + " |")

    foot = _itertext_clean(tw.find("./table-wrap-foot"))
    if foot:
        lines.append(f"*Table note: {foot}*")

    return "\n".join(lines).strip()


def _parse_sec(sec_el: etree._Element, level: int) -> JatsSection:
    title_el = sec_el.find("./title")
    title = _itertext_clean(title_el) or "Untitled Section"
    sec = JatsSection(title=title, level=level)

    for child in sec_el:
        tag = _local_name(child.tag)
        if tag == "title":
            continue
        if tag == "sec":
            sec.subsections.append(_parse_sec(child, level + 1))
        elif tag == "table-wrap":
            md = _parse_table_wrap(child)
            if md:
                sec.tables_md.append(md)
        elif tag in ("p", "list", "disp-quote", "boxed-text", "preformat"):
            txt = _itertext_clean(child)
            if txt:
                sec.paragraphs.append(txt)
        elif tag == "fig":
            lbl = _itertext_clean(child.find("./label"))
            cap = _itertext_clean(child.find("./caption"))
            marker = f"[Figure: {lbl}] {cap}".strip() if lbl or cap else ""
            if marker:
                sec.paragraphs.append(marker)
    return sec


def _get_href(el: etree._Element | None) -> str | None:
    if el is None:
        return None
    for k, v in el.attrib.items():
        if k == _XLINK_HREF or k.lower().endswith("href"):
            return str(v).strip()
    return None


def _build_pmc_asset_url(pmcid: str, href: str | None) -> str | None:
    if not href:
        return None
    if href.lower().startswith(("http://", "https://")):
        return href
    clean_href = href.lstrip("/")
    num = pmcid.upper().removeprefix("PMC")
    if num.isdigit():
        return f"https://pmc.ncbi.nlm.nih.gov/articles/instance/{num}/bin/{clean_href}"
    return f"https://europepmc.org/articles/{pmcid}/bin/{clean_href}"


def parse_jats_xml(xml_text: str, pmcid: str) -> ParsedJatsArticle:
    """Parse JATS XML into structured sections, tables, and figure/supplement asset manifests."""
    parser = etree.XMLParser(recover=True, resolve_entities=False)
    root = etree.fromstring(xml_text.encode("utf-8", errors="replace"), parser=parser)
    if root is None:
        raise ValueError("Empty or invalid JATS XML")

    article = root if _local_name(root.tag) == "article" else root.find(".//article")
    if article is None:
        article = root

    title = _itertext_clean(article.find(".//front/article-meta/title-group/article-title"))
    abstract_parts = [_itertext_clean(p) for p in article.findall(".//front/article-meta/abstract//p")]
    abstract = "\n\n".join(p for p in abstract_parts if p)
    if not abstract:
        abstract = _itertext_clean(article.find(".//front/article-meta/abstract"))

    sections: list[JatsSection] = []
    body = article.find("./body")
    if body is not None:
        for child in body:
            tag = _local_name(child.tag)
            if tag == "sec":
                sections.append(_parse_sec(child, 2))
            elif tag == "p":
                txt = _itertext_clean(child)
                if txt:
                    if not sections:
                        sections.append(JatsSection(title="Body", level=2))
                    sections[0].paragraphs.append(txt)
            elif tag == "table-wrap":
                md = _parse_table_wrap(child)
                if md:
                    if not sections:
                        sections.append(JatsSection(title="Body", level=2))
                    sections[-1].tables_md.append(md)

    back_sections: list[JatsSection] = []
    back = article.find("./back")
    if back is not None:
        for child in back:
            tag = _local_name(child.tag)
            if tag in ("ack", "notes", "fn-group", "app-group", "sec"):
                if tag == "app-group":
                    for app in child.findall("./app"):
                        app_title = _itertext_clean(app.find("./title")) or "Appendix"
                        s = JatsSection(title=app_title, level=2)
                        for p in app.findall(".//p"):
                            t = _itertext_clean(p)
                            if t:
                                s.paragraphs.append(t)
                        if s.paragraphs:
                            back_sections.append(s)
                else:
                    s = _parse_sec(child, 2)
                    if s.title == "Untitled Section":
                        s.title = tag.capitalize()
                    if s.paragraphs or s.subsections or s.tables_md:
                        back_sections.append(s)

    assets: list[AssetItem] = []
    seen_assets: set[tuple[str, str]] = set()

    for idx, fig in enumerate(article.findall(".//fig"), start=1):
        lbl = _itertext_clean(fig.find("./label")) or f"Figure {idx}"
        cap = _itertext_clean(fig.find("./caption"))
        graphic = fig.find(".//graphic")
        href = _get_href(graphic)
        name = (href.rsplit("/", 1)[-1] if href else f"fig_{idx}").strip()
        key = ("figure", name)
        if key not in seen_assets:
            seen_assets.add(key)
            assets.append(
                AssetItem(
                    kind="figure",
                    name=name,
                    label=lbl,
                    caption=cap,
                    url=_build_pmc_asset_url(pmcid, href),
                    source="jats_xml",
                )
            )

    for idx, sup in enumerate(article.findall(".//supplementary-material"), start=1):
        lbl = _itertext_clean(sup.find("./label")) or f"Supplement {idx}"
        cap = _itertext_clean(sup.find("./caption"))
        media = sup.find(".//media")
        href = _get_href(media) or _get_href(sup)
        name = (href.rsplit("/", 1)[-1] if href else f"supplement_{idx}").strip()
        key = ("supplement", name)
        if key not in seen_assets:
            seen_assets.add(key)
            assets.append(
                AssetItem(
                    kind="supplement",
                    name=name,
                    label=lbl,
                    caption=cap,
                    url=_build_pmc_asset_url(pmcid, href),
                    source="jats_xml",
                )
            )

    return ParsedJatsArticle(
        pmcid=pmcid,
        title=title,
        abstract=abstract,
        sections=sections,
        back_sections=back_sections,
        assets=assets,
    )


def _filter_section(sec: JatsSection, terms: list[str]) -> JatsSection | None:
    low_title = sec.title.lower()
    if any(t in low_title for t in terms):
        return sec
    kept_subs = [sub for sub in (_filter_section(s, terms) for s in sec.subsections) if sub is not None]
    if kept_subs:
        return JatsSection(title=sec.title, level=sec.level, subsections=kept_subs)
    return None


def _render_outline(sections: list[JatsSection], lines: list[str]) -> None:
    for sec in sections:
        indent = "  " * max(0, sec.level - 2)
        lines.append(
            f"{indent}- {sec.title} (~{sec.total_char_count()} chars, {len(sec.tables_md)} tables)"
        )
        if sec.subsections:
            _render_outline(sec.subsections, lines)


def format_jats_markdown(
    parsed: ParsedJatsArticle,
    *,
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
    include_back: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Render structured JATS content into Markdown with outline/section/char budget controls."""
    terms = [s.strip().lower() for s in (sections_filter or []) if s.strip()]
    active_sections = parsed.sections + (parsed.back_sections if include_back else [])
    if terms:
        active_sections = [
            fs for fs in (_filter_section(s, terms) for s in active_sections) if fs is not None
        ]

    lines: list[str] = []
    if parsed.title:
        lines.append(f"# {parsed.title}")
        lines.append("")
    if parsed.abstract:
        lines.append("## Abstract")
        lines.append("")
        lines.append(parsed.abstract)
        lines.append("")

    if outline:
        lines.append("## Outline")
        lines.append("")
        _render_outline(active_sections, lines)
        if parsed.assets:
            lines.append("")
            lines.append("## Assets Summary")
            lines.append("")
            for a in parsed.assets:
                lines.append(f"- [{a.kind}] {a.label or a.name}: {a.caption[:140]}")
        md = "\n".join(lines).strip() + "\n"
        return md, {"outline": True, "section_count": len(active_sections), "truncated": False, "omitted_sections": []}

    omitted_sections: list[str] = []
    truncated = False
    used_chars = len("\n".join(lines))

    def _emit(sec: JatsSection) -> None:
        nonlocal used_chars, truncated
        heading = "#" * min(6, max(2, sec.level)) + f" {sec.title}"
        if max_chars is not None and used_chars + len(heading) + 2 > max_chars:
            truncated = True
            omitted_sections.append(sec.title)
            return

        lines.append(heading)
        lines.append("")
        used_chars += len(heading) + 2

        for block in sec.paragraphs + sec.tables_md:
            if max_chars is not None and used_chars + len(block) + 2 > max_chars:
                remaining = max(0, max_chars - used_chars - 20)
                if remaining > 40:
                    lines.append(block[:remaining].rstrip() + " ...[truncated]")
                    lines.append("")
                truncated = True
                omitted_sections.append(f"{sec.title} (partial)")
                return
            lines.append(block)
            lines.append("")
            used_chars += len(block) + 2

        for sub in sec.subsections:
            if truncated:
                omitted_sections.append(sub.title)
            else:
                _emit(sub)

    for sec in active_sections:
        if truncated:
            omitted_sections.append(sec.title)
        else:
            _emit(sec)

    md = "\n".join(lines).strip() + "\n"
    return md, {
        "outline": False,
        "section_count": len(active_sections),
        "truncated": truncated,
        "omitted_sections": omitted_sections,
        "char_count": len(md),
    }


async def fetch_jats_xml(pmcid: str, config: AppConfig) -> tuple[str, str]:
    """Fetch JATS full-text XML from Europe PMC first, then NCBI PMC E-Fetch."""
    norm_pmc = pmcid.upper()
    if not norm_pmc.startswith("PMC"):
        norm_pmc = f"PMC{norm_pmc}"
    num = norm_pmc.removeprefix("PMC")

    async with httpx.AsyncClient(
        timeout=config.http_timeout,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_UA},
    ) as client:
        # 1. Europe PMC REST fullTextXML
        try:
            r1 = await client.get(f"https://www.ebi.ac.uk/europepmc/webservices/rest/{norm_pmc}/fullTextXML")
            if r1.status_code == 200 and "<article" in r1.text[:4000]:
                return r1.text, "europepmc_xml"
        except httpx.HTTPError:
            pass

        # 2. NCBI E-utilities efetch db=pmc
        params: dict[str, Any] = {"db": "pmc", "id": num, "retmode": "xml"}
        if config.ncbi_api_key:
            params["api_key"] = config.ncbi_api_key
        try:
            r2 = await client.get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi", params=params)
            if r2.status_code == 200 and "<article" in r2.text[:4000]:
                return r2.text, "ncbi_pmc_xml"
        except httpx.HTTPError:
            pass

    raise RuntimeError(f"JATS full-text XML not available on Europe PMC or NCBI PMC for {norm_pmc}")


async def fetch_arxiv_html_markdown(
    arxiv_id: str,
    config: AppConfig,
    *,
    outline: bool = False,
    sections_filter: list[str] | None = None,
    max_chars: int | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Best-effort structured Markdown extraction from arXiv HTML (`https://arxiv.org/html/{id}`)."""
    url = f"https://arxiv.org/html/{arxiv_id}"
    async with httpx.AsyncClient(
        timeout=config.http_timeout,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_UA},
    ) as client:
        try:
            resp = await client.get(url)
            if resp.status_code != 200 or "<article" not in resp.text:
                return None
        except httpx.HTTPError:
            return None

    soup = BeautifulSoup(resp.text, "lxml")
    article = soup.find("article")
    if article is None:
        return None

    title_el = article.find(["h1", "h2"], class_=re.compile(r"ltx_title_document")) or article.find("h1")
    title = " ".join(title_el.get_text(" ", strip=True).split()) if title_el else ""
    abs_el = article.find(class_=re.compile(r"ltx_abstract"))
    abstract = " ".join(abs_el.get_text(" ", strip=True).split()) if abs_el else ""

    sections: list[JatsSection] = []
    for sec_el in article.find_all("section", class_=re.compile(r"ltx_section"), recursive=False) or article.find_all("section", class_=re.compile(r"ltx_section")):
        h = sec_el.find(["h2", "h3", "h4"])
        sec_title = " ".join(h.get_text(" ", strip=True).split()) if h else "Section"
        paras = [" ".join(p.get_text(" ", strip=True).split()) for p in sec_el.find_all("p")]
        paras = [p for p in paras if p]
        if paras:
            sections.append(JatsSection(title=sec_title, level=2, paragraphs=paras))

    if not sections:
        return None

    parsed = ParsedJatsArticle(pmcid=arxiv_id, title=title, abstract=abstract, sections=sections, source="arxiv_html")
    md, info = format_jats_markdown(
        parsed,
        outline=outline,
        sections_filter=sections_filter,
        max_chars=max_chars,
        include_back=False,
    )
    info["source"] = "arxiv_html"
    info["url"] = url
    return md, info
