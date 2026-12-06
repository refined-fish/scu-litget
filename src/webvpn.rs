use regex::Regex;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::sync::OnceLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use url::Url;

use crate::models::{default_browser_ua, AccessPlan, AppError, PaperMetadata};
use crate::paths::{write_atomic, RootPaths};

pub const WEBVPN_HOST: &str = "webvpn.scu.edu.cn";
pub const SCU_ID_HOST: &str = "id.scu.edu.cn";
pub const SCU_SHIB_IDP_HOST: &str = "idp.scu.edu.cn";
pub const SCU_CARSI_ENTITY_ID: &str = "https://idp.scu.edu.cn/idp/shibboleth";
pub const CARSI_DS_URL: &str = "https://ds.carsi.edu.cn/ds/index.html";
const ACL_CACHE_TTL_SECS: u64 = 7 * 24 * 3600;

fn known_webvpn_acl(domain: &str) -> Option<bool> {
    match domain {
        "www.sciencedirect.com"
        | "pdf.sciencedirectassets.com"
        | "www.cell.com"
        | "link.springer.com"
        | "www.nature.com"
        | "onlinelibrary.wiley.com"
        | "jamanetwork.com"
        | "academic.oup.com"
        | "www.tandfonline.com"
        | "journals.sagepub.com"
        | "pubs.acs.org"
        | "pubs.rsc.org"
        | "ieeexplore.ieee.org"
        | "kns.cnki.net"
        | "www.wanfangdata.com.cn"
        | "lib.scu.edu.cn"
        | "id.scu.edu.cn" => Some(true),
        "www.thelancet.com"
        | "www.science.org"
        | "science.org"
        | "www.pnas.org"
        | "pnas.org"
        | "www.nejm.org"
        | "nejm.org"
        | "www.bmj.com"
        | "journals.lww.com"
        | "api.elsevier.com"
        | "arxiv.org"
        | "export.arxiv.org"
        | "www.biorxiv.org"
        | "biorxiv.org"
        | "www.medrxiv.org"
        | "medrxiv.org" => Some(false),
        _ => None,
    }
}

pub fn escape_webvpn_host(host: &str) -> String {
    host.trim()
        .to_lowercase()
        .replace('-', "--")
        .replace('.', "-")
}

pub fn unescape_webvpn_host(escaped: &str) -> String {
    const PLACEHOLDER: &str = "\x00";
    escaped
        .replace("--", PLACEHOLDER)
        .replace('-', ".")
        .replace(PLACEHOLDER, "-")
        .to_lowercase()
}

pub fn is_webvpn_url(raw_url: &str) -> bool {
    let Ok(u) = Url::parse(raw_url) else {
        return false;
    };
    let h = u.host_str().unwrap_or("").to_lowercase();
    h == WEBVPN_HOST || h.ends_with(&format!(".{WEBVPN_HOST}"))
}

pub fn to_webvpn_url(raw_url: &str) -> Result<String, AppError> {
    if is_webvpn_url(raw_url) {
        return Ok(raw_url.to_string());
    }
    let parsed = Url::parse(raw_url)
        .map_err(|e| AppError::input(format!("无法转写 WebVPN URL '{raw_url}'：{e}")))?;
    let scheme = parsed.scheme().to_lowercase();
    if scheme != "http" && scheme != "https" {
        return Err(AppError::input(format!("不支持的 URL 协议：{scheme}")));
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| AppError::input(format!("URL 缺少主机名：{raw_url}")))?;
    let port = parsed.port().unwrap_or(if scheme == "https" { 443 } else { 80 });
    let vpn_host = format!("{scheme}-{}-{port}.{WEBVPN_HOST}", escape_webvpn_host(host));

    let mut rebuilt = parsed.clone();
    let _ = rebuilt.set_scheme("https");
    let _ = rebuilt.set_port(None);
    rebuilt
        .set_host(Some(&vpn_host))
        .map_err(|e| AppError::input(format!("构造 WebVPN 域名失败：{e}")))?;
    Ok(rebuilt.to_string())
}

pub fn from_webvpn_url(vpn_url: &str) -> String {
    let Ok(parsed) = Url::parse(vpn_url) else {
        return vpn_url.to_string();
    };
    let host = parsed.host_str().unwrap_or("").to_lowercase();
    let suffix = format!(".{WEBVPN_HOST}");
    if !host.ends_with(&suffix) {
        return vpn_url.to_string();
    }
    let prefix = &host[..host.len() - suffix.len()];
    static SUB_RE: OnceLock<Regex> = OnceLock::new();
    let re = SUB_RE.get_or_init(|| Regex::new(r"(?i)^(https?)-([a-z0-9-]+)-(\d+)$").unwrap());
    let Some(cap) = re.captures(prefix) else {
        return vpn_url.to_string();
    };
    let orig_scheme = cap[1].to_lowercase();
    let orig_host = unescape_webvpn_host(&cap[2]);
    let orig_port: u16 = cap[3].parse().unwrap_or(443);
    let default_port = if orig_scheme == "https" { 443 } else { 80 };

    let mut rebuilt = parsed.clone();
    if rebuilt.set_scheme(&orig_scheme).is_err() {
        return vpn_url.to_string();
    }
    if rebuilt.set_host(Some(&orig_host)).is_err() {
        return vpn_url.to_string();
    }
    let _ = rebuilt.set_port(if orig_port == default_port {
        None
    } else {
        Some(orig_port)
    });
    rebuilt.to_string()
}

#[derive(Serialize, Deserialize)]
struct AclCacheEntry {
    allowed: bool,
    checked_at: u64,
}

pub async fn probe_webvpn_acl(
    domain: &str,
    paths: &RootPaths,
    timeout_sec: f64,
    force_refresh: bool,
) -> bool {
    let norm = domain.trim().to_lowercase();
    if norm.is_empty() {
        return false;
    }
    if !force_refresh {
        if let Some(seed) = known_webvpn_acl(&norm) {
            return seed;
        }
    }

    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let cache_path = paths.acl_cache_path();
    let mut cache: HashMap<String, AclCacheEntry> = fs::read_to_string(&cache_path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default();

    if !force_refresh {
        if let Some(entry) = cache.get(&norm) {
            if now.saturating_sub(entry.checked_at) < ACL_CACHE_TTL_SECS {
                return entry.allowed;
            }
        }
    }

    let Ok(probe_url) = to_webvpn_url(&format!("https://{norm}/")) else {
        return false;
    };
    let allowed = match reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs_f64(timeout_sec.min(8.0)))
        .user_agent(default_browser_ua())
        .build()
    {
        Ok(client) => match client.get(&probe_url).send().await {
            Ok(resp) => {
                let st = resp.status().as_u16();
                st != 403 && st < 500
            }
            Err(_) => false,
        },
        Err(_) => false,
    };

    cache.insert(
        norm,
        AclCacheEntry {
            allowed,
            checked_at: now,
        },
    );
    if let Ok(bytes) = serde_json::to_vec_pretty(&cache) {
        let _ = write_atomic(&cache_path, &bytes);
    }
    allowed
}

pub fn build_carsi_wayfless_url(raw_url: &str, entity_id: &str) -> Option<String> {
    let parsed = Url::parse(raw_url.trim()).ok()?;
    let scheme = parsed.scheme().to_lowercase();
    if scheme != "http" && scheme != "https" {
        return None;
    }
    let host = parsed.host_str()?.to_lowercase();
    let rel = match parsed.query() {
        Some(q) if !q.is_empty() => format!("{}?{q}", parsed.path()),
        _ => parsed.path().to_string(),
    };
    let https_url = if scheme == "http" {
        format!("https://{host}{rel}")
    } else {
        raw_url.trim().to_string()
    };

    let q_idp = urlencoding::encode(entity_id);
    let q_full = urlencoding::encode(&https_url);
    let q_rel = urlencoding::encode(&rel);

    const ATYPON_HOSTS: &[&str] = &[
        "www.science.org",
        "science.org",
        "www.pnas.org",
        "pnas.org",
        "www.nejm.org",
        "nejm.org",
        "www.thelancet.com",
        "thelancet.com",
        "www.cell.com",
        "cell.com",
        "onlinelibrary.wiley.com",
        "pubs.acs.org",
        "www.tandfonline.com",
        "journals.sagepub.com",
        "dl.acm.org",
        "www.ahajournals.org",
        "pubs.rsna.org",
        "www.atsjournals.org",
        "journals.asm.org",
        "www.annualreviews.org",
    ];
    if ATYPON_HOSTS.contains(&host.as_str())
        || host.ends_with(".science.org")
        || host.ends_with(".onlinelibrary.wiley.com")
    {
        return Some(format!(
            "https://{host}/action/ssostart?idp={q_idp}&redirectUri={q_rel}"
        ));
    }
    if matches!(
        host.as_str(),
        "www.nature.com" | "nature.com" | "link.springer.com"
    ) {
        return Some(format!(
            "https://sp.springer.com/saml/login?idp={q_idp}&targetUrl={q_full}"
        ));
    }
    if host == "ieeexplore.ieee.org" {
        return Some(format!(
            "https://ieeexplore.ieee.org/servlet/wayf.jsp?entityId={q_idp}&url={q_full}"
        ));
    }
    if host == "www.sciencedirect.com" {
        return Some(format!(
            "https://auth.elsevier.com/ShibAuth/institutionLogin?entityID={q_idp}&appReturnURL={q_full}"
        ));
    }
    if matches!(
        host.as_str(),
        "academic.oup.com" | "www.cambridge.org" | "iopscience.iop.org"
    ) {
        return Some(format!(
            "https://{host}/Shibboleth.sso/Login?entityID={q_idp}&target={q_full}"
        ));
    }
    None
}

pub fn build_institutional_target_url(
    meta: &PaperMetadata,
    plan: &AccessPlan,
) -> Result<String, AppError> {
    if let Some(doi) = meta.doi.as_deref() {
        let low_doi = doi.to_lowercase();
        if (low_doi.starts_with("10.1038/") || low_doi.starts_with("10.1007/"))
            && plan.scu_channel == "webvpn"
        {
            return to_webvpn_url(&format!("https://link.springer.com/article/{doi}"));
        }
    }
    if plan.scu_channel == "webvpn" {
        if let Some(vpn_u) = plan.webvpn_target_url.as_deref() {
            return Ok(vpn_u.to_string());
        }
    }
    if let Some(pii) = meta.pii.as_deref() {
        return to_webvpn_url(&format!(
            "https://www.sciencedirect.com/science/article/pii/{pii}"
        ));
    }
    if let Some(land) = meta.landing_url.as_deref() {
        return Ok(land.to_string());
    }
    if let Some(doi) = meta.doi.as_deref() {
        return Ok(format!("https://doi.org/{doi}"));
    }
    Err(AppError::input("目标文献缺少可用的落地页 URL 或 DOI。"))
}
