use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::sync::OnceLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use url::Url;

use crate::cache::{self, CachedL1Record};
use crate::config::AppConfig;
use crate::identifiers::{canonical_slug, normalize_pii, parse_identifier};
use crate::models::{default_browser_ua, AccessPlan, AppError, PaperMetadata, ParsedIdentifier};
use crate::paths::RootPaths;
use crate::webvpn::{
    build_carsi_wayfless_url, probe_webvpn_acl, to_webvpn_url, CARSI_DS_URL, SCU_CARSI_ENTITY_ID,
};

fn strip_html_tags(text: &str) -> String {
    static TAG_RE: OnceLock<Regex> = OnceLock::new();
    let re = TAG_RE.get_or_init(|| Regex::new(r"<[^>]+>").unwrap());
    re.replace_all(text, " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn strip_id_url(val: Option<&str>, pattern: &str) -> Option<String> {
    let raw = val?.trim();
    if raw.is_empty() {
        return None;
    }
    let re = Regex::new(pattern).ok()?;
    if let Some(cap) = re.captures(raw) {
        Some(cap[1].to_string())
    } else {
        Some(raw.to_string())
    }
}

pub fn reconstruct_openalex_abstract(inv: &Value) -> String {
    let Some(obj) = inv.as_object() else {
        return String::new();
    };
    let mut pairs: Vec<(i64, &str)> = Vec::new();
    for (word, positions) in obj {
        if let Some(arr) = positions.as_array() {
            for pos in arr {
                if let Some(idx) = pos.as_i64() {
                    pairs.push((idx, word.as_str()));
                }
            }
        }
    }
    if pairs.is_empty() {
        return String::new();
    }
    pairs.sort_by_key(|(idx, _)| *idx);
    pairs
        .into_iter()
        .map(|(_, w)| w)
        .collect::<Vec<_>>()
        .join(" ")
}

fn dedup_http_urls(candidates: Vec<Option<String>>) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for raw in candidates.into_iter().flatten() {
        let s = raw.trim().to_string();
        let low = s.to_lowercase();
        if (low.starts_with("http://") || low.starts_with("https://")) && seen.insert(s.clone()) {
            out.push(s);
        }
    }
    out
}

async fn fetch_json_with_timeout(
    client: &reqwest::Client,
    url: &str,
    query: &[(&str, String)],
    req_timeout: Option<Duration>,
) -> Option<Value> {
    let mut req = client.get(url);
    if !query.is_empty() {
        req = req.query(query);
    }
    if let Some(t) = req_timeout {
        req = req.timeout(t);
    }
    let resp = req.send().await.ok()?;
    if resp.status().as_u16() != 200 {
        return None;
    }
    let v: Value = resp.json().await.ok()?;
    if v.is_object() {
        Some(v)
    } else {
        None
    }
}

async fn fetch_json(client: &reqwest::Client, url: &str, query: &[(&str, String)]) -> Option<Value> {
    fetch_json_with_timeout(client, url, query, None).await
}

async fn query_openalex(client: &reqwest::Client, parsed: &ParsedIdentifier) -> Option<Value> {
    if let Some(doi) = parsed.doi.as_deref() {
        let encoded = urlencoding::encode(doi).replace("%2F", "/");
        return fetch_json(
            client,
            &format!("https://api.openalex.org/works/doi:{encoded}"),
            &[],
        )
        .await;
    }
    if let Some(pmid) = parsed.pmid.as_deref() {
        return fetch_json(
            client,
            &format!("https://api.openalex.org/works/pmid:{pmid}"),
            &[],
        )
        .await;
    }
    if let Some(pmcid) = parsed.pmcid.as_deref() {
        let num = pmcid.to_uppercase().trim_start_matches("PMC").to_string();
        let filter = format!("ids.pmcid:https://www.ncbi.nlm.nih.gov/pmc/articles/{num}");
        let res = fetch_json(
            client,
            "https://api.openalex.org/works",
            &[("filter", filter), ("per-page", "1".to_string())],
        )
        .await?;
        return res.get("results")?.as_array()?.first().cloned();
    }
    None
}

async fn query_epmc(client: &reqwest::Client, parsed: &ParsedIdentifier) -> Option<Value> {
    let query = if let Some(pmcid) = parsed.pmcid.as_deref() {
        format!("PMCID:{pmcid}")
    } else if let Some(pmid) = parsed.pmid.as_deref() {
        format!("EXT_ID:{pmid} AND SRC:MED")
    } else if let Some(doi) = parsed.doi.as_deref() {
        format!("DOI:\"{doi}\"")
    } else {
        return None;
    };
    let data = fetch_json_with_timeout(
        client,
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        &[
            ("query", query),
            ("resultType", "core".to_string()),
            ("format", "json".to_string()),
            ("pageSize", "1".to_string()),
        ],
        Some(Duration::from_secs(7)),
    )
    .await?;
    data.get("resultList")?
        .get("result")?
        .as_array()?
        .first()
        .cloned()
}

async fn query_ncbi_idconv(client: &reqwest::Client, id_val: Option<String>) -> Option<Value> {
    let id = id_val?;
    let data = fetch_json(
        client,
        "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/",
        &[("ids", id), ("format", "json".to_string())],
    )
    .await?;
    let rec = data.get("records")?.as_array()?.first()?.clone();
    if rec.get("errmsg").is_some() {
        None
    } else {
        Some(rec)
    }
}

async fn query_crossref(client: &reqwest::Client, doi: Option<String>) -> Option<Value> {
    let d = doi?;
    let encoded = urlencoding::encode(&d).replace("%2F", "/");
    let data = fetch_json(
        client,
        &format!("https://api.crossref.org/works/{encoded}"),
        &[],
    )
    .await?;
    let msg = data.get("message")?.clone();
    if msg.is_object() {
        Some(msg)
    } else {
        None
    }
}

async fn resolve_elsevier_pii(no_redir_client: &reqwest::Client, doi: &str) -> Option<String> {
    static PII_URL_RE: OnceLock<Regex> = OnceLock::new();
    let re = PII_URL_RE.get_or_init(|| Regex::new(r"(?i)/pii/([A-Z0-9-]+)").unwrap());
    let encoded = urlencoding::encode(doi).replace("%2F", "/");
    let resp = no_redir_client
        .get(format!(
            "https://linkinghub.elsevier.com/retrieve/doi/{encoded}"
        ))
        .send()
        .await
        .ok()?;
    if let Some(loc) = resp.headers().get("location").and_then(|v| v.to_str().ok()) {
        if let Some(cap) = re.captures(loc) {
            return Some(normalize_pii(&cap[1]));
        }
    }
    if resp.status().as_u16() == 200 {
        if let Ok(txt) = resp.text().await {
            if let Some(cap) = re.captures(&txt) {
                return Some(normalize_pii(&cap[1]));
            }
        }
    }
    None
}

async fn probe_doi_redirect(no_redir_client: &reqwest::Client, doi: &str) -> Option<String> {
    let encoded = urlencoding::encode(doi).replace("%2F", "/");
    let resp = no_redir_client
        .get(format!("https://doi.org/{encoded}"))
        .send()
        .await
        .ok()?;
    resp.headers()
        .get("location")
        .and_then(|v| v.to_str().ok())
        .map(ToString::to_string)
}

fn extract_pii_from_crossref(cr: &Value) -> Option<String> {
    static PII_EXACT: OnceLock<Regex> = OnceLock::new();
    let re = PII_EXACT.get_or_init(|| Regex::new(r"^[SB][0-9X]{16}$").unwrap());
    let arr = cr.get("alternative-id")?.as_array()?;
    for item in arr {
        if let Some(s) = item.as_str() {
            let cand = normalize_pii(s);
            if re.is_match(&cand) {
                return Some(cand);
            }
        }
    }
    None
}

fn infer_publisher_url_from_doi(doi: &str) -> Option<String> {
    let clean = doi.trim();
    let low = clean.to_lowercase();
    if let Some(rest) = clean.get(8..).filter(|_| low.starts_with("10.1038/")) {
        return Some(format!("https://www.nature.com/articles/{rest}"));
    }
    if low.starts_with("10.1007/") {
        return Some(format!("https://link.springer.com/article/{clean}"));
    }
    if low.starts_with("10.1126/") {
        return Some(format!("https://www.science.org/doi/{clean}"));
    }
    if low.starts_with("10.1021/") {
        return Some(format!("https://pubs.acs.org/doi/{clean}"));
    }
    if low.starts_with("10.1002/") || low.starts_with("10.1111/") {
        return Some(format!("https://onlinelibrary.wiley.com/doi/{clean}"));
    }
    if low.starts_with("10.1073/") {
        return Some(format!("https://www.pnas.org/doi/{clean}"));
    }
    if low.starts_with("10.1056/") {
        return Some(format!("https://www.nejm.org/doi/full/{clean}"));
    }
    None
}

/// Resolve L1 paper metadata and SCU routing plan, backed by idempotent local cache (`<ROOT>/cache/<slug>/meta.json`).
pub async fn resolve_paper_l1(
    raw_identifier: &str,
    paths: &RootPaths,
    config: &AppConfig,
    refresh: bool,
) -> Result<(CachedL1Record, bool), AppError> {
    let parsed = parse_identifier(raw_identifier)?;
    if !refresh {
        if let Some(hit) = cache::load_l1(paths, &parsed.slug) {
            let is_stale_shell = hit.metadata.sources.is_empty()
                && hit.metadata.title.is_empty()
                && hit.parsed.kind != "url";
            if !is_stale_shell {
                return Ok((hit, true));
            }
        }
    }

    let timeout = Duration::from_secs_f64(config.network.timeout_sec.clamp(5.0, 60.0));
    let client = reqwest::Client::builder()
        .timeout(timeout)
        .user_agent(default_browser_ua())
        .build()
        .map_err(|e| AppError::service(format!("初始化 HTTP 客户端失败：{e}")))?;
    let no_redir_client = reqwest::Client::builder()
        .timeout(Duration::from_secs(10))
        .redirect(reqwest::redirect::Policy::none())
        .user_agent(default_browser_ua())
        .build()
        .map_err(|e| AppError::service(format!("初始化 HTTP 探测客户端失败：{e}")))?;

    let mut meta = PaperMetadata {
        doi: parsed.doi.clone(),
        pmid: parsed.pmid.clone(),
        pmcid: parsed.pmcid.clone(),
        pii: parsed.pii.clone(),
        landing_url: parsed.url.clone(),
        ..Default::default()
    };
    let mut primary_candidates: Vec<Option<String>> = Vec::new();

    let (oa_opt, epmc_opt) = tokio::join!(
        query_openalex(&client, &parsed),
        query_epmc(&client, &parsed)
    );

    if let Some(oa) = oa_opt {
        meta.sources.push("openalex".to_string());
        meta.openalex_id = strip_id_url(oa.get("id").and_then(Value::as_str), r"(?i)(W\d+)$");
        meta.title = oa
            .get("title")
            .or_else(|| oa.get("display_name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        meta.year = oa
            .get("publication_year")
            .and_then(Value::as_i64)
            .map(|y| y as i32);
        if let Some(ids) = oa.get("ids").and_then(Value::as_object) {
            if meta.doi.is_none() {
                meta.doi = strip_id_url(
                    ids.get("doi")
                        .or_else(|| oa.get("doi"))
                        .and_then(Value::as_str),
                    r"(?i)doi\.org/(.+)$",
                );
            }
            if meta.pmid.is_none() {
                meta.pmid = strip_id_url(ids.get("pmid").and_then(Value::as_str), r"/(\d+)$");
            }
            if meta.pmcid.is_none() {
                if let Some(num) = strip_id_url(
                    ids.get("pmcid").and_then(Value::as_str),
                    r"(?i)(?:PMC|articles/)(\d+)",
                ) {
                    meta.pmcid = Some(format!("PMC{num}"));
                }
            }
        }
        if let Some(auths) = oa.get("authorships").and_then(Value::as_array) {
            meta.authors = auths
                .iter()
                .filter_map(|a| {
                    a.get("author")
                        .and_then(|au| au.get("display_name"))
                        .and_then(Value::as_str)
                        .map(|s| s.trim().to_string())
                        .filter(|s| !s.is_empty())
                })
                .collect();
        }
        if let Some(ploc) = oa.get("primary_location").and_then(Value::as_object) {
            if let Some(jname) = ploc
                .get("source")
                .and_then(|s| s.get("display_name"))
                .and_then(Value::as_str)
            {
                meta.journal = jname.trim().to_string();
            }
            primary_candidates.push(
                ploc.get("landing_page_url")
                    .and_then(Value::as_str)
                    .map(ToString::to_string),
            );
        }
        if let Some(oa_blk) = oa.get("open_access").and_then(Value::as_object) {
            meta.is_open_access = oa_blk.get("is_oa").and_then(Value::as_bool);
            meta.oa_status = oa_blk
                .get("oa_status")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToString::to_string);
            meta.oa_url = oa_blk
                .get("oa_url")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToString::to_string);
        }
        if let Some(inv) = oa.get("abstract_inverted_index") {
            let abs = reconstruct_openalex_abstract(inv);
            if !abs.is_empty() {
                meta.abstract_text = abs;
            }
        }
    }

    if let Some(epmc) = epmc_opt {
        meta.sources.push("europepmc".to_string());
        if meta.title.is_empty() {
            if let Some(t) = epmc.get("title").and_then(Value::as_str) {
                meta.title = strip_html_tags(t);
            }
        }
        if meta.year.is_none() {
            if let Some(py) = epmc.get("pubYear").and_then(Value::as_str) {
                meta.year = py.get(..4).and_then(|s| s.parse::<i32>().ok());
            }
        }
        if meta.journal.is_empty() {
            if let Some(jt) = epmc
                .get("journalInfo")
                .and_then(|j| j.get("journal"))
                .and_then(|j| j.get("title"))
                .and_then(Value::as_str)
            {
                meta.journal = jt.trim().to_string();
            }
        }
        if let Some(abs) = epmc.get("abstractText").and_then(Value::as_str) {
            let clean_abs = strip_html_tags(abs);
            if !clean_abs.is_empty() {
                meta.abstract_text = clean_abs;
            }
        }
        if meta.authors.is_empty() {
            if let Some(alist) = epmc
                .get("authorList")
                .and_then(|l| l.get("author"))
                .and_then(Value::as_array)
            {
                meta.authors = alist
                    .iter()
                    .filter_map(|a| a.get("fullName").and_then(Value::as_str))
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect();
            }
        }
        if meta.pmid.is_none() {
            meta.pmid = epmc
                .get("pmid")
                .and_then(Value::as_str)
                .map(|s| s.trim().to_string());
        }
        if meta.pmcid.is_none() {
            meta.pmcid = epmc
                .get("pmcid")
                .and_then(Value::as_str)
                .map(|s| s.trim().to_uppercase());
        }
        if meta.doi.is_none() {
            meta.doi = epmc
                .get("doi")
                .and_then(Value::as_str)
                .map(|s| s.trim().to_string());
        }
        if meta.is_open_access.is_none() {
            if let Some(oa_flag) = epmc.get("isOpenAccess").and_then(Value::as_str) {
                if oa_flag.eq_ignore_ascii_case("Y") {
                    meta.is_open_access = Some(true);
                } else if oa_flag.eq_ignore_ascii_case("N") {
                    meta.is_open_access = Some(false);
                }
            }
        }
    }

    let idconv_target = meta
        .pmcid
        .clone()
        .or_else(|| meta.pmid.clone())
        .or_else(|| meta.doi.clone());
    let (idconv_opt, cr_opt) = tokio::join!(
        query_ncbi_idconv(&client, idconv_target),
        query_crossref(&client, meta.doi.clone())
    );

    if let Some(idc) = idconv_opt {
        meta.sources.push("ncbi_idconv".to_string());
        if meta.pmcid.is_none() {
            meta.pmcid = idc
                .get("pmcid")
                .and_then(Value::as_str)
                .map(|s| s.to_uppercase());
        }
        if meta.pmid.is_none() {
            meta.pmid = idc.get("pmid").and_then(|v| {
                v.as_str()
                    .map(ToString::to_string)
                    .or_else(|| v.as_i64().map(|n| n.to_string()))
            });
        }
        if meta.doi.is_none() {
            meta.doi = idc
                .get("doi")
                .and_then(Value::as_str)
                .map(ToString::to_string);
        }
    }

    let mut cr_resource_url: Option<String> = None;
    if let Some(cr) = &cr_opt {
        meta.sources.push("crossref".to_string());
        if meta.title.is_empty() {
            if let Some(t) = cr
                .get("title")
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(Value::as_str)
            {
                meta.title = strip_html_tags(t);
            }
        }
        if meta.journal.is_empty() {
            if let Some(ct) = cr
                .get("container-title")
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(Value::as_str)
            {
                meta.journal = ct.trim().to_string();
            }
        }
        if meta.abstract_text.is_empty() {
            if let Some(abs) = cr.get("abstract").and_then(Value::as_str) {
                meta.abstract_text = strip_html_tags(abs);
            }
        }
        if meta.authors.is_empty() {
            if let Some(alist) = cr.get("author").and_then(Value::as_array) {
                meta.authors = alist
                    .iter()
                    .filter_map(|a| {
                        let given = a.get("given").and_then(Value::as_str).unwrap_or("").trim();
                        let fam = a.get("family").and_then(Value::as_str).unwrap_or("").trim();
                        let joined = format!("{given} {fam}").trim().to_string();
                        if joined.is_empty() {
                            None
                        } else {
                            Some(joined)
                        }
                    })
                    .collect();
            }
        }
        if meta.year.is_none() {
            meta.year = cr
                .get("issued")
                .and_then(|i| i.get("date-parts"))
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(Value::as_array)
                .and_then(|p| p.first())
                .and_then(Value::as_i64)
                .map(|y| y as i32);
        }
        if meta.pii.is_none() {
            meta.pii = extract_pii_from_crossref(cr);
        }
        cr_resource_url = cr
            .get("resource")
            .and_then(|r| r.get("primary"))
            .and_then(|p| p.get("URL"))
            .and_then(Value::as_str)
            .map(ToString::to_string);
    }

    if meta.pii.is_none() {
        if let Some(doi) = meta.doi.as_deref() {
            if doi.starts_with("10.1016/") {
                meta.pii = resolve_elsevier_pii(&no_redir_client, doi).await;
            }
        }
    }

    // Determine publisher landing URL
    let mut url_candidates: Vec<Option<String>> = Vec::new();
    if let Some(pii) = meta.pii.as_deref() {
        url_candidates.push(Some(format!(
            "https://www.sciencedirect.com/science/article/pii/{pii}"
        )));
    }
    url_candidates.push(cr_resource_url);
    url_candidates.extend(primary_candidates);
    if let Some(u) = parsed.url.as_deref() {
        if !u.contains("doi.org/") && !u.contains("pubmed.ncbi.nlm.nih.gov") {
            url_candidates.push(Some(u.to_string()));
        }
    }

    let mut deduped = dedup_http_urls(url_candidates);
    if deduped.is_empty() {
        if let Some(doi) = meta.doi.as_deref() {
            if let Some(redir) = probe_doi_redirect(&no_redir_client, doi).await {
                if redir.starts_with("http://") || redir.starts_with("https://") {
                    deduped.push(redir);
                }
            }
            if deduped.is_empty() {
                if let Some(inferred) = infer_publisher_url_from_doi(doi) {
                    deduped.push(inferred);
                }
            }
            deduped.push(format!("https://doi.org/{doi}"));
        }
    }
    meta.landing_url = deduped.first().cloned().or_else(|| parsed.url.clone());
    meta.candidate_urls = deduped;

    // Upgrade known publishers from http:// to https://
    if let Some(land) = meta.landing_url.clone() {
        if land.starts_with("http://") {
            if let Ok(u) = Url::parse(&land) {
                if let Some(h) = u.host_str() {
                    let upgraded = land.replacen("http://", "https://", 1);
                    meta.landing_url = Some(upgraded);
                    meta.publisher_domain = Some(h.to_lowercase());
                }
            }
        } else if let Ok(u) = Url::parse(&land) {
            meta.publisher_domain = u.host_str().map(|h| h.to_lowercase());
        }
    }

    let domain = meta.publisher_domain.clone();
    let webvpn_ok = if let Some(dom) = domain.as_deref() {
        probe_webvpn_acl(dom, paths, config.network.timeout_sec, refresh).await
    } else {
        false
    };

    let target_for_route = if let Some(pii) = meta.pii.as_deref() {
        Some(format!(
            "https://www.sciencedirect.com/science/article/pii/{pii}"
        ))
    } else {
        meta.landing_url.clone()
    };

    let webvpn_target_url = if webvpn_ok || meta.pii.is_some() {
        target_for_route
            .as_deref()
            .and_then(|u| to_webvpn_url(u).ok())
    } else {
        None
    };
    let effective_webvpn = webvpn_target_url.is_some();
    let scu_channel = if effective_webvpn { "webvpn" } else { "carsi" }.to_string();
    let carsi_sso_url = target_for_route
        .as_deref()
        .and_then(|u| build_carsi_wayfless_url(u, SCU_CARSI_ENTITY_ID));
    let note = if effective_webvpn {
        "Domain supported by SCU WebVPN institutional channel.".to_string()
    } else if carsi_sso_url.is_some() {
        "Domain routed via SCU CARSI (Shibboleth WAYFless institutional SSO).".to_string()
    } else {
        "Domain outside WebVPN whitelist; routed via SCU CARSI institutional access.".to_string()
    };

    let plan = AccessPlan {
        scu_channel,
        webvpn_supported: effective_webvpn,
        webvpn_target_url,
        carsi_sso_url,
        carsi_login_url: CARSI_DS_URL.to_string(),
        publisher_domain: domain,
        note,
    };

    let canon = canonical_slug(&parsed, Some(&meta));
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let rec = CachedL1Record {
        cached_at: now,
        canonical_slug: canon.clone(),
        parsed: parsed.clone(),
        metadata: meta,
        access_plan: plan,
    };

    let should_persist = !rec.metadata.sources.is_empty()
        || !rec.metadata.title.is_empty()
        || rec.metadata.pii.is_some()
        || parsed.kind == "url";
    if should_persist {
        cache::save_l1(paths, &rec, config.cache.max_mb)?;
        // If raw input slug differed (e.g. PMID resolved to DOI), store alias pointer preserving true `canonical_slug`
        if parsed.slug != canon {
            let _ = cache::save_l1_at_slug(paths, &parsed.slug, &rec, config.cache.max_mb);
        }
    }

    Ok((rec, false))
}

pub fn build_l1_response(paths: &RootPaths, rec: &CachedL1Record, from_cache: bool) -> Value {
    let ident = rec
        .metadata
        .doi
        .as_deref()
        .unwrap_or(&rec.parsed.raw);
    let slug = &rec.canonical_slug;
    let l2_cached = cache::has_l2(paths, slug);
    let l3_cached = cache::has_l3(paths, slug);

    let next_commands = vec![
        format!("scu-litget text \"{ident}\" --compact"),
        format!("scu-litget assets \"{ident}\" --compact"),
        format!("scu-litget pdf \"{ident}\" -o ./downloads --compact"),
    ];

    let mut meta_out = json!({ "next_commands": next_commands });
    if rec.metadata.is_open_access == Some(true) {
        meta_out["oa_notice"] = json!(
            "Open-access article detected; prefer direct web fetch or lightweight public tools unless publisher layout PDF, high-res figures, or gated supplements are needed."
        );
    }

    crate::models::make_ok(
        json!({
            "canonical_slug": slug,
            "cached": from_cache,
            "parsed": rec.parsed,
            "metadata": {
                "title": rec.metadata.title,
                "authors": rec.metadata.authors,
                "journal": rec.metadata.journal,
                "year": rec.metadata.year,
                "doi": rec.metadata.doi,
                "pmid": rec.metadata.pmid,
                "pmcid": rec.metadata.pmcid,
                "pii": rec.metadata.pii,
                "openalex_id": rec.metadata.openalex_id,
                "is_open_access": rec.metadata.is_open_access,
                "oa_status": rec.metadata.oa_status,
                "oa_url": rec.metadata.oa_url,
                "abstract": rec.metadata.abstract_text,
                "landing_url": rec.metadata.landing_url,
                "publisher_domain": rec.metadata.publisher_domain,
                "sources": rec.metadata.sources,
            },
            "resources_overview": {
                "has_abstract": !rec.metadata.abstract_text.is_empty(),
                "has_landing_url": rec.metadata.landing_url.is_some(),
                "is_open_access": rec.metadata.is_open_access,
                "oa_status": rec.metadata.oa_status,
                "oa_url": rec.metadata.oa_url,
                "scu_channel": rec.access_plan.scu_channel,
                "carsi_auto_sso": rec.access_plan.carsi_sso_url.is_some(),
                "l2_fulltext_cached": l2_cached,
                "l3_handles_cached": l3_cached,
            },
            "access_plan": rec.access_plan,
        }),
        Some(meta_out),
    )
}
