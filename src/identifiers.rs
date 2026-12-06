use regex::Regex;
use sha1::{Digest, Sha1};
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::OnceLock;
use url::Url;

use crate::models::{AppError, PaperMetadata, ParsedIdentifier};

fn doi_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)").unwrap())
}

fn pmcid_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^(?:pmcid\s*:\s*)?(PMC\d+)$").unwrap())
}

fn pmid_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^(?:pmid\s*:\s*)?(\d{4,10})$").unwrap())
}

fn arxiv_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^(?:arxiv\s*:\s*)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)$",
        )
        .unwrap()
    })
}

fn pii_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\b([SB][0-9X]{16})\b").unwrap())
}

pub fn clean_doi(raw: &str) -> String {
    let decoded = urlencoding::decode(raw)
        .map(|c| c.into_owned())
        .unwrap_or_else(|_| raw.to_string());
    decoded
        .trim()
        .trim_end_matches(&['.', ',', ';', ')', ']', '}', '>'][..])
        .to_string()
}

pub fn normalize_pii(raw: &str) -> String {
    raw.trim()
        .chars()
        .filter(|c| !matches!(c, '-' | '(' | ')' | ' ' | '\t'))
        .collect::<String>()
        .to_uppercase()
}

pub fn make_safe_slug(text: &str, max_len: usize) -> String {
    static NON_SAFE: OnceLock<Regex> = OnceLock::new();
    static MULTI_UNDER: OnceLock<Regex> = OnceLock::new();
    let re_non = NON_SAFE.get_or_init(|| Regex::new(r"[^A-Za-z0-9._-]+").unwrap());
    let re_mul = MULTI_UNDER.get_or_init(|| Regex::new(r"_+").unwrap());

    let step1 = re_non.replace_all(text.trim(), "_");
    let step2 = re_mul.replace_all(&step1, "_");
    let cleaned = step2.trim_matches(&['.', '_', '-'][..]);
    let base = if cleaned.is_empty() { "paper" } else { cleaned };
    if base.len() <= max_len {
        return base.to_string();
    }
    let mut hasher = Sha1::new();
    hasher.update(text.as_bytes());
    let digest = hex::encode(hasher.finalize());
    let head_len = max_len.saturating_sub(9).max(1);
    format!("{}_{}", &base[..head_len.min(base.len())], &digest[..8])
}

pub fn canonical_slug(parsed: &ParsedIdentifier, meta: Option<&PaperMetadata>) -> String {
    if let Some(m) = meta {
        if let Some(doi) = m.doi.as_deref().filter(|s| !s.trim().is_empty()) {
            return make_safe_slug(&clean_doi(doi), 80);
        }
        if let Some(pii) = m.pii.as_deref().filter(|s| !s.trim().is_empty()) {
            return make_safe_slug(&format!("pii_{}", normalize_pii(pii)), 80);
        }
        if let Some(pmc) = m.pmcid.as_deref().filter(|s| !s.trim().is_empty()) {
            return make_safe_slug(&pmc.trim().to_uppercase(), 80);
        }
        if let Some(pmid) = m.pmid.as_deref().filter(|s| !s.trim().is_empty()) {
            return make_safe_slug(&format!("pmid_{}", pmid.trim()), 80);
        }
    }
    parsed.slug.clone()
}

fn parse_arxiv_id(arxiv_id: &str, raw: &str, kind: &str) -> ParsedIdentifier {
    static PDF_SUFFIX: OnceLock<Regex> = OnceLock::new();
    static VER_SUFFIX: OnceLock<Regex> = OnceLock::new();
    let re_pdf = PDF_SUFFIX.get_or_init(|| Regex::new(r"(?i)\.pdf$").unwrap());
    let re_ver = VER_SUFFIX.get_or_init(|| Regex::new(r"(?i)v\d+$").unwrap());

    let clean_id = re_pdf.replace(arxiv_id.trim(), "").to_string();
    let base_id = re_ver.replace(&clean_id, "").to_string();
    let doi = format!("10.48550/arXiv.{base_id}");
    let abs_url = format!("https://arxiv.org/abs/{clean_id}");
    ParsedIdentifier {
        kind: kind.to_string(),
        raw: raw.to_string(),
        value: clean_id,
        doi: Some(doi.clone()),
        url: Some(abs_url),
        slug: make_safe_slug(&doi, 80),
        ..Default::default()
    }
}

pub fn parse_identifier(raw: &str) -> Result<ParsedIdentifier, AppError> {
    let text = raw.trim();
    if text.is_empty() {
        return Err(AppError::input("文献标识符不能为空。"));
    }

    let low = text.to_lowercase();
    if low.starts_with("http://") || low.starts_with("https://") {
        let parsed = Url::parse(text)
            .map_err(|e| AppError::input(format!("无效的文献 URL '{raw}'：{e}")))?;
        let host = parsed.host_str().unwrap_or("").to_lowercase();
        let path = parsed.path();

        if host.contains("arxiv.org") {
            static ARX_PATH: OnceLock<Regex> = OnceLock::new();
            let re = ARX_PATH
                .get_or_init(|| Regex::new(r"(?i)^/(?:abs|pdf|html)/([^?#]+?)(?:\.pdf)?/?$").unwrap());
            if let Some(cap) = re.captures(path) {
                return Ok(parse_arxiv_id(&cap[1], raw, "url"));
            }
            return Ok(ParsedIdentifier {
                kind: "url".to_string(),
                raw: raw.to_string(),
                value: text.to_string(),
                url: Some(text.to_string()),
                slug: make_safe_slug(&format!("{host}_{path}"), 80),
                ..Default::default()
            });
        }

        if host.contains("doi.org") {
            if let Some(cap) = doi_re().captures(path) {
                let doi = clean_doi(&cap[1]);
                if doi.to_lowercase().starts_with("10.48550/arxiv.") {
                    return Ok(parse_arxiv_id(&doi[15..], raw, "doi"));
                }
                return Ok(ParsedIdentifier {
                    kind: "doi".to_string(),
                    raw: raw.to_string(),
                    value: doi.clone(),
                    doi: Some(doi.clone()),
                    url: Some(text.to_string()),
                    slug: make_safe_slug(&doi, 80),
                    ..Default::default()
                });
            }
        }

        if host.contains("pubmed.ncbi.nlm.nih.gov") {
            static PUBMED_PATH: OnceLock<Regex> = OnceLock::new();
            let re = PUBMED_PATH.get_or_init(|| Regex::new(r"/(\d{4,10})/?").unwrap());
            if let Some(cap) = re.captures(path) {
                let pmid = cap[1].to_string();
                return Ok(ParsedIdentifier {
                    kind: "pmid".to_string(),
                    raw: raw.to_string(),
                    value: pmid.clone(),
                    pmid: Some(pmid.clone()),
                    url: Some(text.to_string()),
                    slug: make_safe_slug(&format!("pmid_{pmid}"), 80),
                    ..Default::default()
                });
            }
        }

        if host.contains("pmc.ncbi.nlm.nih.gov")
            || low.contains("ncbi.nlm.nih.gov/pmc")
            || host.contains("europepmc.org")
        {
            static PMC_ANY: OnceLock<Regex> = OnceLock::new();
            let re = PMC_ANY.get_or_init(|| Regex::new(r"(?i)(PMC\d+)").unwrap());
            if let Some(cap) = re.captures(text) {
                let pmcid = cap[1].to_uppercase();
                return Ok(ParsedIdentifier {
                    kind: "pmcid".to_string(),
                    raw: raw.to_string(),
                    value: pmcid.clone(),
                    pmcid: Some(pmcid.clone()),
                    url: Some(text.to_string()),
                    slug: make_safe_slug(&pmcid, 80),
                    ..Default::default()
                });
            }
        }

        if host.contains("sciencedirect.com") {
            let norm_path = normalize_pii(path);
            static SD_PII: OnceLock<Regex> = OnceLock::new();
            let re = SD_PII.get_or_init(|| Regex::new(r"(?i)/PII/([SB][0-9X]{16})").unwrap());
            if let Some(cap) = re.captures(&norm_path).or_else(|| pii_re().captures(path)) {
                let pii = normalize_pii(&cap[1]);
                return Ok(ParsedIdentifier {
                    kind: "url".to_string(),
                    raw: raw.to_string(),
                    value: text.to_string(),
                    pii: Some(pii.clone()),
                    url: Some(text.to_string()),
                    slug: make_safe_slug(&format!("pii_{pii}"), 80),
                    ..Default::default()
                });
            }
        }

        let decoded_url = urlencoding::decode(text)
            .map(|c| c.into_owned())
            .unwrap_or_else(|_| text.to_string());
        let mut doi = doi_re().captures(&decoded_url).map(|c| clean_doi(&c[1]));
        if doi.is_none() && host.contains("nature.com") {
            static NAT_RE: OnceLock<Regex> = OnceLock::new();
            let re = NAT_RE
                .get_or_init(|| Regex::new(r"^/articles/([A-Za-z0-9._-]+?)(?:\.pdf)?/?$").unwrap());
            if let Some(cap) = re.captures(path) {
                doi = Some(format!("10.1038/{}", &cap[1]));
            }
        }
        let slug = make_safe_slug(doi.as_deref().unwrap_or(&format!("{host}_{path}")), 80);
        return Ok(ParsedIdentifier {
            kind: "url".to_string(),
            raw: raw.to_string(),
            value: text.to_string(),
            doi,
            url: Some(text.to_string()),
            slug,
            ..Default::default()
        });
    }

    if low.starts_with("doi:") {
        let cand = text[4..].trim();
        let doi = doi_re()
            .captures(cand)
            .map(|c| clean_doi(&c[1]))
            .unwrap_or_else(|| clean_doi(cand));
        if doi.to_lowercase().starts_with("10.48550/arxiv.") {
            return Ok(parse_arxiv_id(&doi[15..], raw, "doi"));
        }
        return Ok(ParsedIdentifier {
            kind: "doi".to_string(),
            raw: raw.to_string(),
            value: doi.clone(),
            doi: Some(doi.clone()),
            slug: make_safe_slug(&doi, 80),
            ..Default::default()
        });
    }

    if let Some(cap) = pmcid_re().captures(text) {
        let pmcid = cap[1].to_uppercase();
        return Ok(ParsedIdentifier {
            kind: "pmcid".to_string(),
            raw: raw.to_string(),
            value: pmcid.clone(),
            pmcid: Some(pmcid.clone()),
            slug: make_safe_slug(&pmcid, 80),
            ..Default::default()
        });
    }

    if let Some(cap) = pmid_re().captures(text) {
        let pmid = cap[1].to_string();
        return Ok(ParsedIdentifier {
            kind: "pmid".to_string(),
            raw: raw.to_string(),
            value: pmid.clone(),
            pmid: Some(pmid.clone()),
            slug: make_safe_slug(&format!("pmid_{pmid}"), 80),
            ..Default::default()
        });
    }

    if !text.starts_with("10.") {
        if let Some(cap) = arxiv_re().captures(text) {
            return Ok(parse_arxiv_id(&cap[1], raw, "arxiv"));
        }
    }

    if low.starts_with("10.") {
        if let Some(cap) = doi_re().captures(text) {
            let doi = clean_doi(&cap[1]);
            if doi.to_lowercase().starts_with("10.48550/arxiv.") {
                return Ok(parse_arxiv_id(&doi[15..], raw, "doi"));
            }
            return Ok(ParsedIdentifier {
                kind: "doi".to_string(),
                raw: raw.to_string(),
                value: doi.clone(),
                doi: Some(doi.clone()),
                slug: make_safe_slug(&doi, 80),
                ..Default::default()
            });
        }
    }

    let norm_pii = normalize_pii(text);
    if norm_pii.len() == 17 && pii_re().is_match(&norm_pii) {
        return Ok(ParsedIdentifier {
            kind: "pii".to_string(),
            raw: raw.to_string(),
            value: norm_pii.clone(),
            pii: Some(norm_pii.clone()),
            slug: make_safe_slug(&format!("pii_{norm_pii}"), 80),
            ..Default::default()
        });
    }

    Err(AppError::input(format!(
        "无法识别文献标识符 '{raw}'；请提供具体的文章页 URL、DOI、PMID、PMCID 或 Elsevier PII。"
    )))
}

/// Strictly validate an export directory and construct a boundary-safe target file path.
/// Rejects path traversal (`..`), NUL bytes, or filenames escaping `target_dir`.
pub fn resolve_safe_export_path(target_dir: &Path, raw_filename: &str) -> Result<PathBuf, AppError> {
    if raw_filename.contains('\0') || target_dir.to_string_lossy().contains('\0') {
        return Err(AppError::input("导出路径包含非法空字节。"));
    }
    if raw_filename.contains('/') || raw_filename.contains('\\') || raw_filename.contains("..") {
        return Err(AppError::input(format!(
            "拒绝越界导出文件名 '{raw_filename}'：不允许包含路径分隔符或上级目录标记。"
        )));
    }
    for comp in Path::new(raw_filename).components() {
        if matches!(
            comp,
            Component::ParentDir | Component::RootDir | Component::Prefix(_)
        ) {
            return Err(AppError::input(format!(
                "拒绝越界导出文件名 '{raw_filename}'：不允许包含上级目录或根路径。"
            )));
        }
    }

    let base_name = Path::new(raw_filename)
        .file_name()
        .and_then(|s| s.to_str())
        .filter(|s| !s.is_empty() && *s != "." && *s != "..")
        .ok_or_else(|| AppError::input(format!("无效的导出文件名 '{raw_filename}'。")))?;

    let stem = Path::new(base_name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("export");
    let ext = Path::new(base_name)
        .extension()
        .and_then(|s| s.to_str())
        .map(|e| format!(".{}", make_safe_slug(e, 10)))
        .unwrap_or_default();
    let safe_file = format!("{}{}", make_safe_slug(stem, 80), ext);

    fs::create_dir_all(target_dir).map_err(|e| {
        AppError::input(format!(
            "无法创建目标导出目录 {}：{e}",
            target_dir.display()
        ))
    })?;
    let canon_dir = fs::canonicalize(target_dir).map_err(|e| {
        AppError::input(format!(
            "无法解析目标导出目录真实路径 {}：{e}",
            target_dir.display()
        ))
    })?;
    let candidate = canon_dir.join(&safe_file);
    if !candidate.starts_with(&canon_dir) {
        return Err(AppError::input("目标导出路径校验未通过（超出指定导出目录边界）。"));
    }
    Ok(candidate)
}
