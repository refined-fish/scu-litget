"""Unit tests for identifier parsing, Elsevier PII normalization, and SCU WebVPN v2 URL rewriting."""

from __future__ import annotations

from scu_lit.identifiers import make_safe_slug, normalize_pii, parse_identifier
from scu_lit.institutional import build_institutional_target_url
from scu_lit.metadata import _extract_pii_from_crossref, reconstruct_openalex_abstract
from scu_lit.models import AccessPlan, PaperMetadata
from scu_lit.webvpn import (
    escape_webvpn_host,
    from_webvpn_url,
    is_webvpn_url,
    to_webvpn_url,
    unescape_webvpn_host,
)


def test_parse_identifier_variants() -> None:
    p_doi = parse_identifier("https://doi.org/10.1038/s41586-020-2649-2")
    assert p_doi.kind == "doi"
    assert p_doi.doi == "10.1038/s41586-020-2649-2"

    p_doi2 = parse_identifier("doi:10.1016/j.cell.2024.01.001.")
    assert p_doi2.kind == "doi"
    assert p_doi2.doi == "10.1016/j.cell.2024.01.001"

    p_pmid = parse_identifier("32939066")
    assert p_pmid.kind == "pmid"
    assert p_pmid.pmid == "32939066"

    p_pmcid = parse_identifier("pmc7759461")
    assert p_pmcid.kind == "pmcid"
    assert p_pmcid.pmcid == "PMC7759461"

    p_arxiv = parse_identifier("https://arxiv.org/abs/2006.10256v1")
    assert p_arxiv.kind == "arxiv"
    assert p_arxiv.arxiv_id == "2006.10256v1"

    p_sd = parse_identifier("https://www.sciencedirect.com/science/article/pii/S0140673623012345")
    assert p_sd.kind == "url"
    assert p_sd.pii == "S0140673623012345"


def test_normalize_pii_and_crossref_extraction() -> None:
    assert normalize_pii("S0140-6736(23)01234-5") == "S0140673623012345"
    cr = {"alternative-id": ["10.1016/S0140-6736(23)01234-5", "S0140-6736(23)01234-5"]}
    assert _extract_pii_from_crossref(cr) == "S0140673623012345"


def test_webvpn_v2_hyphen_escaping_and_roundtrip() -> None:
    assert escape_webvpn_host("e-learning.scu.edu.cn") == "e--learning-scu-edu-cn"
    assert unescape_webvpn_host("e--learning-scu-edu-cn") == "e-learning.scu.edu.cn"

    orig = "https://www.sciencedirect.com/science/article/pii/S0140673623012345?via=ihub"
    vpn = to_webvpn_url(orig)
    assert vpn == "https://https-www-sciencedirect-com-443.webvpn.scu.edu.cn/science/article/pii/S0140673623012345?via=ihub"
    assert is_webvpn_url(vpn)
    assert to_webvpn_url(vpn) == vpn
    assert from_webvpn_url(vpn) == orig

    # Hyphenated domain roundtrip
    orig_hyphen = "http://e-learning.scu.edu.cn:8080/course/1"
    vpn_hyphen = to_webvpn_url(orig_hyphen)
    assert vpn_hyphen == "https://http-e--learning-scu-edu-cn-8080.webvpn.scu.edu.cn/course/1"
    assert from_webvpn_url(vpn_hyphen) == orig_hyphen


def test_reconstruct_openalex_abstract() -> None:
    inv = {"Resolvin": [0], "D1": [1], "alleviates": [2], "periodontitis.": [3]}
    assert reconstruct_openalex_abstract(inv) == "Resolvin D1 alleviates periodontitis."
    assert make_safe_slug("10.1038/s41586-020-2649-2") == "10.1038_s41586-020-2649-2"


def test_arxiv_plan_uses_canonical_arxiv_url() -> None:
    meta = PaperMetadata(arxiv_id="1706.03762", landing_url="https://arxiv.org/abs/1706.03762")
    plan = AccessPlan(
        recommended_tier="arxiv_direct",
        scu_channel="arxiv",
        webvpn_supported=None,
        carsi_target_url=None,
    )
    assert build_institutional_target_url(meta, plan) == "https://arxiv.org/abs/1706.03762"


def test_nature_doi_routes_via_springer_link_on_webvpn() -> None:
    meta = PaperMetadata(
        doi="10.1038/s41584-023-01000-9",
        landing_url="https://www.nature.com/articles/s41584-023-01000-9",
    )
    plan = AccessPlan(
        recommended_tier="scu_webvpn",
        scu_channel="webvpn",
        webvpn_supported=True,
        webvpn_target_url="https://https-www-nature-com-443.webvpn.scu.edu.cn/articles/s41584-023-01000-9",
    )
    assert build_institutional_target_url(meta, plan) == (
        "https://https-link-springer-com-443.webvpn.scu.edu.cn/article/10.1038/s41584-023-01000-9"
    )
