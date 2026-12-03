"""Cross-source metadata resolution, ID crosswalk, OA discovery, and SCU access planning."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import quote, urlparse
import xml.etree.ElementTree as ET

import httpx

from .config import CARSI_DS_URL, DEFAULT_UA, AppConfig
from .identifiers import normalize_pii, parse_identifier
from .models import AccessPlan, PaperMetadata, ParsedIdentifier
from .webvpn import probe_webvpn_acl, to_webvpn_url

_PII_IN_URL_RE = re.compile(r"/pii/([A-Z0-9-]+)", re.IGNORECASE)
_DOI_PREFIX_ELSEVIER = "10.1016/"


def reconstruct_openalex_abstract(inverted_index: dict[str, list[int]] | None) -> str:
    """Reconstruct plain text abstract from OpenAlex `abstract_inverted_index`."""
    if not inverted_index or not isinstance(inverted_index, dict):
        return ""
    pairs: list[tuple[int, str]] = []
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int):
                pairs.append((pos, word))
    if not pairs:
        return ""
    pairs.sort(key=lambda x: x[0])
    return " ".join(word for _, word in pairs).strip()


def _strip_id_url(val: str | None, prefix_pattern: str) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    m = re.search(prefix_pattern, s, re.IGNORECASE)
    return m.group(1) if m else s


def _strip_html_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "").strip()


def _dedup_urls(urls: list[str | None]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if not u:
            continue
        s = str(u).strip()
        if not s.lower().startswith(("http://", "https://")):
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


async def _fetch_json(client: httpx.AsyncClient, url: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    try:
        resp = await client.get(url, params=params)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


async def _query_openalex(
    client: httpx.AsyncClient, parsed: ParsedIdentifier, config: AppConfig
) -> dict[str, Any] | None:
    params: dict[str, Any] = {}
    if config.openalex_api_key:
        params["api_key"] = config.openalex_api_key

    if parsed.doi:
        url = f"https://api.openalex.org/works/doi:{quote(parsed.doi, safe='/')}"
        return await _fetch_json(client, url, params or None)
    if parsed.pmid:
        url = f"https://api.openalex.org/works/pmid:{parsed.pmid}"
        return await _fetch_json(client, url, params or None)
    if parsed.pmcid:
        num = parsed.pmcid.upper().removeprefix("PMC")
        q_params = {**params, "filter": f"ids.pmcid:https://www.ncbi.nlm.nih.gov/pmc/articles/{num}", "per-page": 1}
        res = await _fetch_json(client, "https://api.openalex.org/works", q_params)
        results = (res or {}).get("results")
        if isinstance(results, list) and results:
            return results[0]
    if parsed.arxiv_id:
        base_arxiv = re.sub(r"v\d+$", "", parsed.arxiv_id)
        q_params = {**params, "filter": f"ids.arxiv:https://arxiv.org/abs/{base_arxiv}", "per-page": 1}
        res = await _fetch_json(client, "https://api.openalex.org/works", q_params)
        results = (res or {}).get("results")
        if isinstance(results, list) and results:
            return results[0]
    return None


async def _query_epmc(client: httpx.AsyncClient, parsed: ParsedIdentifier) -> dict[str, Any] | None:
    query = None
    if parsed.pmcid:
        query = f"PMCID:{parsed.pmcid}"
    elif parsed.pmid:
        query = f"EXT_ID:{parsed.pmid} AND SRC:MED"
    elif parsed.doi:
        query = f'DOI:"{parsed.doi}"'
    if not query:
        return None

    data = await _fetch_json(
        client,
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        params={"query": query, "resultType": "core", "format": "json", "pageSize": 1},
    )
    results = ((data or {}).get("resultList") or {}).get("result")
    if isinstance(results, list) and results:
        return results[0]
    return None


async def _query_ncbi_idconv(client: httpx.AsyncClient, id_val: str) -> dict[str, Any] | None:
    data = await _fetch_json(
        client,
        "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/",
        params={"ids": id_val, "format": "json"},
    )
    records = (data or {}).get("records")
    if isinstance(records, list) and records:
        rec = records[0]
        if isinstance(rec, dict) and not rec.get("errmsg"):
            return rec
    return None


async def _query_crossref(client: httpx.AsyncClient, doi: str) -> dict[str, Any] | None:
    data = await _fetch_json(client, f"https://api.crossref.org/works/{quote(doi, safe='/')}")
    msg = (data or {}).get("message")
    return msg if isinstance(msg, dict) else None


async def _query_unpaywall(client: httpx.AsyncClient, doi: str, email: str) -> dict[str, Any] | None:
    if not email or not doi:
        return None
    return await _fetch_json(
        client,
        f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}",
        params={"email": email},
    )


async def _query_arxiv_api(client: httpx.AsyncClient, arxiv_id: str) -> dict[str, Any] | None:
    try:
        resp = await client.get(
            "https://export.arxiv.org/api/query",
            params={"id_list": arxiv_id},
        )
        if resp.status_code != 200:
            return None
        root = ET.fromstring(resp.text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entry = root.find("atom:entry", ns)
        if entry is None:
            return None
        title = " ".join((entry.findtext("atom:title", default="", namespaces=ns)).split())
        summary = " ".join((entry.findtext("atom:summary", default="", namespaces=ns)).split())
        published = entry.findtext("atom:published", default="", namespaces=ns)
        year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None
        authors = [
            " ".join((a.findtext("atom:name", default="", namespaces=ns)).split())
            for a in entry.findall("atom:author", ns)
        ]
        doi_el = entry.find("{http://arxiv.org/schemas/atom}doi")
        doi_val = doi_el.text.strip() if doi_el is not None and doi_el.text else None
        return {
            "title": title,
            "abstract": summary,
            "year": year,
            "authors": [a for a in authors if a],
            "doi": doi_val,
        }
    except (httpx.HTTPError, ET.ParseError):
        return None


async def _resolve_elsevier_pii(client: httpx.AsyncClient, doi: str) -> str | None:
    try:
        resp = await client.get(
            f"https://linkinghub.elsevier.com/retrieve/doi/{quote(doi, safe='/')}",
            follow_redirects=False,
        )
        loc = resp.headers.get("Location") or resp.headers.get("location") or ""
        m = _PII_IN_URL_RE.search(loc)
        if m:
            return normalize_pii(m.group(1))
        if resp.status_code == 200:
            m2 = _PII_IN_URL_RE.search(resp.text)
            if m2:
                return normalize_pii(m2.group(1))
    except httpx.HTTPError:
        pass
    return None


async def _probe_doi_redirect_host(client: httpx.AsyncClient, doi: str) -> str | None:
    try:
        resp = await client.get(f"https://doi.org/{quote(doi, safe='/')}", follow_redirects=False)
        loc = resp.headers.get("Location") or resp.headers.get("location")
        if loc:
            return loc
    except httpx.HTTPError:
        pass
    return None


def _extract_pii_from_crossref(cr: dict[str, Any] | None) -> str | None:
    if not cr:
        return None
    alt_ids = cr.get("alternative-id")
    if isinstance(alt_ids, list):
        for item in alt_ids:
            cand = normalize_pii(str(item))
            if re.fullmatch(r"[SB][0-9X]{16}", cand):
                return cand
    return None


async def resolve_paper(raw_identifier: str, config: AppConfig) -> tuple[ParsedIdentifier, PaperMetadata, AccessPlan]:
    """Resolve an identifier across OpenAlex, Europe PMC, NCBI IDConv, Crossref, and optional Unpaywall."""
    parsed = parse_identifier(raw_identifier)
    meta = PaperMetadata(
        doi=parsed.doi,
        pmid=parsed.pmid,
        pmcid=parsed.pmcid,
        arxiv_id=parsed.arxiv_id,
        pii=parsed.pii,
        landing_url=parsed.url,
    )
    oa_pdf_candidates: list[str | None] = []
    primary_landing_candidates: list[str | None] = []
    fallback_landing_candidates: list[str | None] = []

    async with httpx.AsyncClient(
        timeout=config.http_timeout,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_UA},
    ) as client:
        oa_task = _query_openalex(client, parsed, config)
        epmc_task = _query_epmc(client, parsed)
        oa_data, epmc_data = await asyncio.gather(oa_task, epmc_task)

        # Backfill identifiers from OpenAlex
        if oa_data:
            meta.sources.append("openalex")
            meta.openalex_id = _strip_id_url(oa_data.get("id"), r"(W\d+)$")
            meta.title = str(oa_data.get("title") or oa_data.get("display_name") or "").strip()
            meta.year = oa_data.get("publication_year") if isinstance(oa_data.get("publication_year"), int) else None
            ids = oa_data.get("ids") or {}
            if not meta.doi:
                meta.doi = _strip_id_url(ids.get("doi") or oa_data.get("doi"), r"doi\.org/(.+)$")
            if not meta.pmid and ids.get("pmid"):
                meta.pmid = _strip_id_url(ids.get("pmid"), r"/(\d+)$")
            if not meta.pmcid and ids.get("pmcid"):
                num = _strip_id_url(ids.get("pmcid"), r"(?:PMC|articles/)(\d+)")
                if num:
                    meta.pmcid = f"PMC{num}"
            if not meta.arxiv_id and ids.get("arxiv"):
                meta.arxiv_id = _strip_id_url(ids.get("arxiv"), r"arxiv\.org/abs/(.+)$")

            authorships = oa_data.get("authorships") or []
            if isinstance(authorships, list):
                meta.authors = [
                    str((a.get("author") or {}).get("display_name") or "").strip()
                    for a in authorships
                    if isinstance(a, dict) and (a.get("author") or {}).get("display_name")
                ]

            primary_loc = oa_data.get("primary_location") or {}
            src = primary_loc.get("source") or {}
            if isinstance(src, dict) and src.get("display_name"):
                meta.journal = str(src["display_name"]).strip()

            oa_info = oa_data.get("open_access") or {}
            if isinstance(oa_info, dict):
                meta.is_oa = bool(oa_info.get("is_oa")) or meta.is_oa
                meta.oa_status = str(oa_info.get("oa_status") or meta.oa_status)

            best_oa = oa_data.get("best_oa_location") or {}
            if isinstance(best_oa, dict):
                oa_pdf_candidates.append(best_oa.get("pdf_url"))
                fallback_landing_candidates.append(best_oa.get("landing_page_url"))
            if isinstance(primary_loc, dict):
                if primary_loc.get("is_oa"):
                    oa_pdf_candidates.append(primary_loc.get("pdf_url"))
                primary_landing_candidates.append(primary_loc.get("landing_page_url"))
            for loc in oa_data.get("locations") or []:
                if not isinstance(loc, dict):
                    continue
                if loc.get("is_oa"):
                    oa_pdf_candidates.append(loc.get("pdf_url"))
                fallback_landing_candidates.append(loc.get("landing_page_url"))

            inv_abs = oa_data.get("abstract_inverted_index")
            if inv_abs and not meta.abstract:
                meta.abstract = reconstruct_openalex_abstract(inv_abs)

        # Backfill from Europe PMC (preferred abstract quality + PMC/EPMC availability)
        if epmc_data:
            meta.sources.append("europepmc")
            if not meta.title and epmc_data.get("title"):
                meta.title = _strip_html_tags(str(epmc_data["title"]))
            if not meta.year and epmc_data.get("pubYear"):
                try:
                    meta.year = int(str(epmc_data["pubYear"])[:4])
                except ValueError:
                    pass
            if not meta.journal:
                ji = (epmc_data.get("journalInfo") or {}).get("journal") or {}
                if isinstance(ji, dict) and ji.get("title"):
                    meta.journal = str(ji["title"]).strip()
            if epmc_data.get("abstractText"):
                meta.abstract = " ".join(_strip_html_tags(str(epmc_data["abstractText"])).split())
            if not meta.authors:
                alist = (epmc_data.get("authorList") or {}).get("author") or []
                if isinstance(alist, list):
                    meta.authors = [
                        str(a.get("fullName") or "").strip()
                        for a in alist
                        if isinstance(a, dict) and a.get("fullName")
                    ]
            if not meta.pmid and epmc_data.get("pmid"):
                meta.pmid = str(epmc_data["pmid"]).strip()
            if not meta.pmcid and epmc_data.get("pmcid"):
                meta.pmcid = str(epmc_data["pmcid"]).strip().upper()
            if not meta.doi and epmc_data.get("doi"):
                meta.doi = str(epmc_data["doi"]).strip()

            meta.in_pmc = str(epmc_data.get("inPMC") or "").upper() == "Y"
            meta.in_epmc = str(epmc_data.get("inEPMC") or "").upper() == "Y"
            is_oa_epmc = str(epmc_data.get("isOpenAccess") or "").upper() == "Y"
            if is_oa_epmc:
                meta.is_oa = True
                if meta.oa_status == "unknown":
                    meta.oa_status = "pmc_or_epmc_oa"

            ft_urls = ((epmc_data.get("fullTextUrlList") or {}).get("fullTextUrl")) or []
            if isinstance(ft_urls, list):
                for item in ft_urls:
                    if not isinstance(item, dict):
                        continue
                    doc_style = str(item.get("documentStyle") or "").lower()
                    avail = str(item.get("availabilityCode") or "").upper()
                    u = item.get("url")
                    if doc_style == "pdf" and avail in ("OA", "F"):
                        oa_pdf_candidates.append(u)
                    elif doc_style == "html" and avail in ("OA", "F"):
                        fallback_landing_candidates.append(u)

        # If we still lack PMCID or DOI, try NCBI ID Converter + Crossref + arXiv + optional Unpaywall
        idconv_target = meta.pmcid or meta.pmid or meta.doi
        follow_tasks: list[Any] = []
        need_idconv = bool(idconv_target and (not meta.pmcid or not meta.doi or not meta.pmid))
        need_crossref = bool(meta.doi)
        need_arxiv = bool(meta.arxiv_id and (not meta.title or not meta.abstract))
        need_unpaywall = bool(meta.doi and config.unpaywall_email)

        follow_tasks.append(_query_ncbi_idconv(client, idconv_target) if need_idconv and idconv_target else asyncio.sleep(0))
        follow_tasks.append(_query_crossref(client, meta.doi) if need_crossref and meta.doi else asyncio.sleep(0))
        follow_tasks.append(_query_arxiv_api(client, meta.arxiv_id) if need_arxiv and meta.arxiv_id else asyncio.sleep(0))
        follow_tasks.append(
            _query_unpaywall(client, meta.doi, config.unpaywall_email)
            if need_unpaywall and meta.doi
            else asyncio.sleep(0)
        )

        idconv_res, cr_res, arxiv_res, upw_res = await asyncio.gather(*follow_tasks)

        if isinstance(idconv_res, dict):
            meta.sources.append("ncbi_idconv")
            if not meta.pmcid and idconv_res.get("pmcid"):
                meta.pmcid = str(idconv_res["pmcid"]).upper()
                meta.in_pmc = True
            if not meta.pmid and idconv_res.get("pmid"):
                meta.pmid = str(idconv_res["pmid"])
            if not meta.doi and idconv_res.get("doi"):
                meta.doi = str(idconv_res["doi"])

        if isinstance(cr_res, dict):
            meta.sources.append("crossref")
            if not meta.title:
                titles = cr_res.get("title") or []
                if titles:
                    meta.title = _strip_html_tags(str(titles[0]))
            if not meta.journal:
                ct = cr_res.get("container-title") or []
                if ct:
                    meta.journal = str(ct[0]).strip()
            if not meta.abstract and cr_res.get("abstract"):
                meta.abstract = " ".join(_strip_html_tags(str(cr_res["abstract"])).split())
            if not meta.authors and isinstance(cr_res.get("author"), list):
                meta.authors = [
                    " ".join(p for p in [a.get("given", ""), a.get("family", "")] if p).strip()
                    for a in cr_res["author"]
                    if isinstance(a, dict)
                ]
            if not meta.year:
                issued = ((cr_res.get("issued") or {}).get("date-parts") or [[]])[0]
                if issued and isinstance(issued[0], int):
                    meta.year = issued[0]
            if not meta.pii:
                meta.pii = _extract_pii_from_crossref(cr_res)
            if cr_res.get("URL"):
                primary_landing_candidates.append(cr_res.get("URL"))
            for link in cr_res.get("link") or []:
                if isinstance(link, dict) and "pdf" in str(link.get("content-type") or "").lower():
                    if meta.is_oa:
                        oa_pdf_candidates.append(link.get("URL"))

        if isinstance(arxiv_res, dict):
            meta.sources.append("arxiv")
            if not meta.title:
                meta.title = arxiv_res.get("title", "")
            if not meta.abstract:
                meta.abstract = arxiv_res.get("abstract", "")
            if not meta.year:
                meta.year = arxiv_res.get("year")
            if not meta.authors:
                meta.authors = arxiv_res.get("authors", [])
            if not meta.doi and arxiv_res.get("doi"):
                meta.doi = arxiv_res["doi"]

        if isinstance(upw_res, dict):
            meta.sources.append("unpaywall")
            if upw_res.get("is_oa"):
                meta.is_oa = True
                if meta.oa_status in ("unknown", "closed"):
                    meta.oa_status = str(upw_res.get("oa_status") or "oa")
            best = upw_res.get("best_oa_location") or {}
            if isinstance(best, dict):
                oa_pdf_candidates.append(best.get("url_for_pdf"))
                fallback_landing_candidates.append(best.get("url"))
            for loc in upw_res.get("oa_locations") or []:
                if isinstance(loc, dict):
                    oa_pdf_candidates.append(loc.get("url_for_pdf"))
                    fallback_landing_candidates.append(loc.get("url"))

        # Built-in OA deterministic URLs when PMCID / arXiv ID are known
        if meta.pmcid:
            meta.in_pmc = True
            oa_pdf_candidates.append(
                f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={meta.pmcid}&blobtype=pdf"
            )
            fallback_landing_candidates.append(f"https://pmc.ncbi.nlm.nih.gov/articles/{meta.pmcid}/")
        if meta.arxiv_id:
            meta.is_oa = True
            if meta.oa_status == "unknown":
                meta.oa_status = "green_arxiv"
            oa_pdf_candidates.append(f"https://arxiv.org/pdf/{meta.arxiv_id}.pdf")
            fallback_landing_candidates.append(f"https://arxiv.org/abs/{meta.arxiv_id}")

        # Elsevier 10.1016/* smart PII routing (e.g. Lancet/Cell -> ScienceDirect WebVPN whitelist)
        if meta.doi and meta.doi.lower().startswith(_DOI_PREFIX_ELSEVIER) and not meta.pii:
            meta.pii = await _resolve_elsevier_pii(client, meta.doi)

        if meta.pii:
            sd_url = f"https://www.sciencedirect.com/science/article/pii/{meta.pii}"
            primary_landing_candidates.insert(0, sd_url)

        # Prefer authoritative publisher URL (primary_location / doi.org redirect) over OA mirror repositories
        deduped_primary = _dedup_urls(primary_landing_candidates)
        chosen_landing = next(
            (u for u in deduped_primary if "doi.org" not in (urlparse(u).hostname or "").lower()),
            None,
        )
        if not chosen_landing and meta.doi:
            redirected = await _probe_doi_redirect_host(client, meta.doi)
            if redirected:
                chosen_landing = redirected
        if not chosen_landing:
            deduped_fallback = _dedup_urls(fallback_landing_candidates)
            chosen_landing = next(
                (u for u in deduped_fallback if "doi.org" not in (urlparse(u).hostname or "").lower()),
                deduped_primary[0] if deduped_primary else (deduped_fallback[0] if deduped_fallback else None),
            )

        if not chosen_landing and meta.doi:
            chosen_landing = f"https://doi.org/{meta.doi}"

        meta.landing_url = chosen_landing
        if chosen_landing:
            meta.publisher_domain = (urlparse(chosen_landing).hostname or "").lower() or None
        meta.oa_pdf_urls = _dedup_urls(oa_pdf_candidates)
        meta.sources = list(dict.fromkeys(meta.sources))

    # Build SCU institutional AccessPlan
    notes: list[str] = []
    webvpn_supported: bool | None = None
    webvpn_target_url: str | None = None
    carsi_target_url: str | None = meta.landing_url
    scu_channel = "unknown"

    if meta.pii and meta.publisher_domain and meta.publisher_domain != "www.sciencedirect.com":
        notes.append(
            f"Detected Elsevier PII {meta.pii}; rerouted from {meta.publisher_domain} to ScienceDirect for SCU WebVPN."
        )

    probe_domain = "www.sciencedirect.com" if meta.pii else meta.publisher_domain
    target_for_vpn = (
        f"https://www.sciencedirect.com/science/article/pii/{meta.pii}" if meta.pii else meta.landing_url
    )

    if probe_domain and probe_domain not in ("doi.org", "dx.doi.org"):
        webvpn_supported = await probe_webvpn_acl(
            probe_domain,
            cache_path=config.acl_cache_path,
            timeout=min(config.http_timeout, 10.0),
        )
        if webvpn_supported and target_for_vpn:
            scu_channel = "webvpn"
            webvpn_target_url = to_webvpn_url(target_for_vpn)
        else:
            scu_channel = "carsi"
            notes.append(
                f"Domain '{probe_domain}' is not directly whitelisted on SCU WebVPN (HTTP 403); use CARSI/library portal."
            )
    elif meta.doi:
        scu_channel = "carsi"
        carsi_target_url = CARSI_DS_URL

    if meta.pmcid or (meta.in_pmc or meta.in_epmc) and meta.is_oa:
        recommended_tier = "pmc_jats"
    elif meta.arxiv_id:
        recommended_tier = "arxiv_html"
    elif meta.oa_pdf_urls:
        recommended_tier = "oa_pdf"
    elif scu_channel == "webvpn":
        recommended_tier = "scu_webvpn"
    elif scu_channel == "carsi":
        recommended_tier = "scu_carsi"
    else:
        recommended_tier = "manual_assist"

    plan = AccessPlan(
        recommended_tier=recommended_tier,
        scu_channel=scu_channel,
        webvpn_supported=webvpn_supported,
        webvpn_target_url=webvpn_target_url,
        carsi_target_url=carsi_target_url,
        notes=notes,
    )
    return parsed, meta, plan
