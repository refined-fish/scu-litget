"""Structured data models and standard JSON response envelopes for scu_lit."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class ParsedIdentifier:
    kind: str  # doi | pmid | pmcid | arxiv | pii | url
    raw: str
    value: str
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    arxiv_id: str | None = None
    pii: str | None = None
    url: str | None = None
    slug: str = "paper"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PaperMetadata:
    title: str = ""
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    journal: str = ""
    abstract: str = ""
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    arxiv_id: str | None = None
    pii: str | None = None
    openalex_id: str | None = None
    is_oa: bool = False
    oa_status: str = "unknown"
    oa_pdf_urls: list[str] = field(default_factory=list)
    landing_url: str | None = None
    publisher_domain: str | None = None
    in_pmc: bool = False
    in_epmc: bool = False
    sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AccessPlan:
    recommended_tier: str  # pmc_jats | oa_pdf | arxiv_html | scu_webvpn | scu_carsi | manual_assist
    scu_channel: str  # webvpn | carsi | unknown
    webvpn_supported: bool | None = None
    webvpn_target_url: str | None = None
    carsi_target_url: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AssetItem:
    kind: str  # figure | table | supplement | pdf_embedded_image
    name: str
    label: str = ""
    caption: str = ""
    url: str | None = None
    local_path: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_ok(data: dict[str, Any], meta: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": True, "data": data}
    if meta:
        payload["meta"] = meta
    return payload


def make_error(
    kind: str,
    message: str,
    *,
    hint: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"kind": kind, "message": message}
    if hint:
        err["hint"] = hint
    if details:
        err["details"] = details
    return {"ok": False, "error": err}
