"""Identifier normalization (DOI, PMID, PMCID, PII, publisher URL) and safe filenames for scu_litget."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import unquote, urlparse

from .models import PaperMetadata, ParsedIdentifier

_DOI_RE = re.compile(r"(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", re.IGNORECASE)
_PMCID_RE = re.compile(r"^(?:pmcid\s*:\s*)?(PMC\d+)$", re.IGNORECASE)
_PMID_RE = re.compile(r"^(?:pmid\s*:\s*)?(\d{4,10})$", re.IGNORECASE)
_ARXIV_RE = re.compile(
    r"^(?:arxiv\s*:\s*)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)$",
    re.IGNORECASE,
)
_PII_RE = re.compile(r"\b(S[0-9X]{16}|B[0-9X]{16})\b", re.IGNORECASE)


def _clean_doi(raw_doi: str) -> str:
    doi = unquote(raw_doi).strip()
    return doi.rstrip(".,;)]}>")


def make_safe_slug(text: str, max_len: int = 80) -> str:
    """Create a cross-platform filesystem-safe slug preserving readability."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    if not cleaned:
        cleaned = "paper"
    if len(cleaned) <= max_len:
        return cleaned
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[: max_len - 9]}_{digest}"


def normalize_pii(raw_pii: str) -> str:
    """Normalize Elsevier PII by removing dashes and parentheses."""
    return re.sub(r"[-()\s]", "", raw_pii.strip()).upper()


def canonical_slug(parsed: ParsedIdentifier, meta: PaperMetadata | None = None) -> str:
    """Build a canonical cache slug from resolved metadata (DOI > PII > PMCID > PMID > raw slug)."""
    if meta is not None:
        if meta.doi:
            return make_safe_slug(_clean_doi(meta.doi))
        if meta.pii:
            return make_safe_slug(f"pii_{normalize_pii(meta.pii)}")
        if meta.pmcid:
            return make_safe_slug(meta.pmcid.strip().upper())
        if meta.pmid:
            return make_safe_slug(f"pmid_{meta.pmid.strip()}")
    return parsed.slug


def parse_identifier(raw: str) -> ParsedIdentifier:
    """Parse DOI, PMID, PMCID, Elsevier PII, or publisher article URL for SCU retrieval."""
    text = raw.strip()
    if not text:
        raise ValueError("标识符不能为空。")

    # 1. URL forms
    if text.lower().startswith(("http://", "https://")):
        parsed = urlparse(text)
        host = parsed.netloc.lower()
        path = parsed.path or ""

        if "arxiv.org" in host:
            raise ValueError(
                "`scu-litget` 专职处理需经四川大学机构通道（WebVPN / CARSI）获取的出版商文献，不处理 arXiv 公开预印本。"
            )

        if "doi.org" in host:
            match = _DOI_RE.search(path)
            if match:
                doi = _clean_doi(match.group(1))
                return ParsedIdentifier(
                    kind="doi",
                    raw=raw,
                    value=doi,
                    doi=doi,
                    url=text,
                    slug=make_safe_slug(doi),
                )

        if "pubmed.ncbi.nlm.nih.gov" in host:
            m = re.search(r"/(\d{4,10})/?", path)
            if m:
                pmid = m.group(1)
                return ParsedIdentifier(
                    kind="pmid",
                    raw=raw,
                    value=pmid,
                    pmid=pmid,
                    url=text,
                    slug=make_safe_slug(f"pmid_{pmid}"),
                )

        if "pmc.ncbi.nlm.nih.gov" in host or "ncbi.nlm.nih.gov/pmc" in text.lower() or "europepmc.org" in host:
            m = re.search(r"(PMC\d+)", text, re.IGNORECASE)
            if m:
                pmcid = m.group(1).upper()
                return ParsedIdentifier(
                    kind="pmcid",
                    raw=raw,
                    value=pmcid,
                    pmcid=pmcid,
                    url=text,
                    slug=make_safe_slug(pmcid),
                )

        if "sciencedirect.com" in host:
            m = _PII_RE.search(path)
            if m:
                pii = normalize_pii(m.group(1))
                return ParsedIdentifier(
                    kind="url",
                    raw=raw,
                    value=text,
                    pii=pii,
                    url=text,
                    slug=make_safe_slug(f"pii_{pii}"),
                )

        doi_in_url = _DOI_RE.search(unquote(text))
        doi = _clean_doi(doi_in_url.group(1)) if doi_in_url else None
        if not doi and "nature.com" in host:
            m_nat = re.match(r"^/articles/([A-Za-z0-9._-]+?)(?:\.pdf)?/?$", path)
            if m_nat:
                doi = f"10.1038/{m_nat.group(1)}"
        return ParsedIdentifier(
            kind="url",
            raw=raw,
            value=text,
            doi=doi,
            url=text,
            slug=make_safe_slug(doi or f"{host}_{path}"),
        )

    # 2. Explicit prefixes or standalone IDs
    low = text.lower()
    if low.startswith("doi:"):
        candidate = text[4:].strip()
        match = _DOI_RE.search(candidate)
        doi = _clean_doi(match.group(1) if match else candidate)
        if doi.lower().startswith("10.48550/arxiv."):
            raise ValueError(
                "`scu-litget` 专职处理需经四川大学机构通道（WebVPN / CARSI）获取的出版商文献，不处理 arXiv 公开预印本。"
            )
        return ParsedIdentifier(kind="doi", raw=raw, value=doi, doi=doi, slug=make_safe_slug(doi))

    m_pmc = _PMCID_RE.match(text)
    if m_pmc:
        pmcid = m_pmc.group(1).upper()
        return ParsedIdentifier(kind="pmcid", raw=raw, value=pmcid, pmcid=pmcid, slug=make_safe_slug(pmcid))

    m_pmid = _PMID_RE.match(text)
    if m_pmid:
        pmid = m_pmid.group(1)
        return ParsedIdentifier(
            kind="pmid",
            raw=raw,
            value=pmid,
            pmid=pmid,
            slug=make_safe_slug(f"pmid_{pmid}"),
        )

    m_arxiv = _ARXIV_RE.match(text)
    if m_arxiv and not text.startswith("10."):
        raise ValueError(
            "`scu-litget` 专职处理需经四川大学机构通道（WebVPN / CARSI）获取的出版商文献，不处理 arXiv 公开预印本。"
        )

    m_doi = _DOI_RE.search(text)
    if m_doi and text.lower().startswith("10."):
        doi = _clean_doi(m_doi.group(1))
        if doi.lower().startswith("10.48550/arxiv."):
            raise ValueError(
                "`scu-litget` 专职处理需经四川大学机构通道（WebVPN / CARSI）获取的出版商文献，不处理 arXiv 公开预印本。"
            )
        return ParsedIdentifier(kind="doi", raw=raw, value=doi, doi=doi, slug=make_safe_slug(doi))

    m_pii = _PII_RE.fullmatch(normalize_pii(text))
    if m_pii:
        pii = normalize_pii(m_pii.group(1))
        return ParsedIdentifier(kind="pii", raw=raw, value=pii, pii=pii, slug=make_safe_slug(f"pii_{pii}"))

    raise ValueError(
        f"无法识别标识符 '{raw}'；请输入出版商文献的 DOI、PMID、PMCID、Elsevier PII 或文章 URL。"
    )
