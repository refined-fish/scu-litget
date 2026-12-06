use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::models::{AccessPlan, AssetItem, AppError, PaperMetadata, ParsedIdentifier};
use crate::paths::{secure_dir, write_atomic, RootPaths};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CachedL1Record {
    pub cached_at: u64,
    pub canonical_slug: String,
    pub parsed: ParsedIdentifier,
    pub metadata: PaperMetadata,
    pub access_plan: AccessPlan,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CachedL2Meta {
    pub cached_at: u64,
    pub source: String,
    pub page_count: usize,
    pub url: String,
    pub title: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CachedL3Manifest {
    pub cached_at: u64,
    pub referer_url: String,
    pub assets: Vec<AssetItem>,
}

#[derive(Debug, Clone, Serialize)]
pub struct CacheStatusSummary {
    pub cache_dir: String,
    pub entry_count: usize,
    pub total_bytes: u64,
    pub total_mb: f64,
    pub max_mb: u64,
    pub evicted_entries: usize,
    pub evicted_bytes: u64,
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn touch_entry(entry_dir: &Path) {
    let stamp = entry_dir.join(".last_access");
    let _ = fs::write(stamp, now_secs().to_string());
}

fn entry_last_access(entry_dir: &Path) -> u64 {
    let stamp = entry_dir.join(".last_access");
    if let Ok(txt) = fs::read_to_string(&stamp) {
        if let Ok(ts) = txt.trim().parse::<u64>() {
            return ts;
        }
    }
    fs::metadata(entry_dir)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn dir_size_bytes(dir: &Path) -> u64 {
    let Ok(rd) = fs::read_dir(dir) else {
        return 0;
    };
    let mut sum = 0u64;
    for entry in rd.flatten() {
        let p = entry.path();
        if let Ok(meta) = entry.metadata() {
            if meta.is_file() {
                sum = sum.saturating_add(meta.len());
            } else if meta.is_dir() {
                sum = sum.saturating_add(dir_size_bytes(&p));
            }
        }
    }
    sum
}

pub fn load_l1(paths: &RootPaths, slug: &str) -> Option<CachedL1Record> {
    let dir = paths.paper_cache_dir(slug);
    let p = dir.join("meta.json");
    if !p.is_file() {
        return None;
    }
    let raw = fs::read_to_string(&p).ok()?;
    let rec = serde_json::from_str::<CachedL1Record>(&raw).ok()?;
    touch_entry(&dir);
    Some(rec)
}

pub fn save_l1_at_slug(
    paths: &RootPaths,
    slug: &str,
    rec: &CachedL1Record,
    max_mb: u64,
) -> Result<(), AppError> {
    let dir = paths.paper_cache_dir(slug);
    secure_dir(&dir)?;
    let bytes = serde_json::to_vec_pretty(rec)
        .map_err(|e| AppError::service(format!("序列化 L1 缓存失败：{e}")))?;
    write_atomic(&dir.join("meta.json"), &bytes)?;
    touch_entry(&dir);
    let _ = enforce_quota(paths, max_mb);
    Ok(())
}

pub fn save_l1(paths: &RootPaths, rec: &CachedL1Record, max_mb: u64) -> Result<(), AppError> {
    save_l1_at_slug(paths, &rec.canonical_slug, rec, max_mb)
}

pub fn has_l2(paths: &RootPaths, slug: &str) -> bool {
    let dir = paths.paper_cache_dir(slug);
    dir.join("fulltext.md").is_file() && dir.join("fulltext_meta.json").is_file()
}

pub fn load_l2(paths: &RootPaths, slug: &str) -> Option<(String, CachedL2Meta)> {
    let dir = paths.paper_cache_dir(slug);
    let md_path = dir.join("fulltext.md");
    let meta_path = dir.join("fulltext_meta.json");
    if !md_path.is_file() || !meta_path.is_file() {
        return None;
    }
    let md = fs::read_to_string(&md_path).ok()?;
    if md.trim().len() < 200 {
        return None;
    }
    let meta_raw = fs::read_to_string(&meta_path).ok()?;
    let meta = serde_json::from_str::<CachedL2Meta>(&meta_raw).ok()?;
    touch_entry(&dir);
    Some((md, meta))
}

pub fn save_l2(
    paths: &RootPaths,
    slug: &str,
    markdown: &str,
    meta: &CachedL2Meta,
    max_mb: u64,
) -> Result<PathBuf, AppError> {
    let clean = markdown.trim();
    if clean.len() < 200 {
        return Err(AppError::service("提取到的正文内容过短，已拒绝写入本地幂等缓存。"));
    }
    let dir = paths.paper_cache_dir(slug);
    secure_dir(&dir)?;
    let md_path = dir.join("fulltext.md");
    write_atomic(&md_path, format!("{clean}\n").as_bytes())?;
    let meta_bytes = serde_json::to_vec_pretty(meta)
        .map_err(|e| AppError::service(format!("序列化 L2 元数据失败：{e}")))?;
    write_atomic(&dir.join("fulltext_meta.json"), &meta_bytes)?;
    touch_entry(&dir);
    let _ = enforce_quota(paths, max_mb);
    Ok(md_path)
}

pub fn has_l3(paths: &RootPaths, slug: &str) -> bool {
    paths.paper_cache_dir(slug).join("assets_manifest.json").is_file()
}

pub fn load_l3(paths: &RootPaths, slug: &str) -> Option<CachedL3Manifest> {
    let dir = paths.paper_cache_dir(slug);
    let p = dir.join("assets_manifest.json");
    if !p.is_file() {
        return None;
    }
    let raw = fs::read_to_string(&p).ok()?;
    let mut rec = serde_json::from_str::<CachedL3Manifest>(&raw).ok()?;
    // Enforce L3 governance rule: never retain binary file paths as cached content in manifest
    for item in &mut rec.assets {
        item.local_path = None;
    }
    touch_entry(&dir);
    Some(rec)
}

pub fn save_l3(
    paths: &RootPaths,
    slug: &str,
    referer_url: &str,
    assets: &[AssetItem],
    max_mb: u64,
) -> Result<PathBuf, AppError> {
    let dir = paths.paper_cache_dir(slug);
    secure_dir(&dir)?;
    let mut clean_assets = assets.to_vec();
    for a in &mut clean_assets {
        a.local_path = None;
    }
    let rec = CachedL3Manifest {
        cached_at: now_secs(),
        referer_url: referer_url.to_string(),
        assets: clean_assets,
    };
    let p = dir.join("assets_manifest.json");
    let bytes = serde_json::to_vec_pretty(&rec)
        .map_err(|e| AppError::service(format!("序列化 L3 句柄清单失败：{e}")))?;
    write_atomic(&p, &bytes)?;
    touch_entry(&dir);
    let _ = enforce_quota(paths, max_mb);
    Ok(p)
}

/// Enforce configurable LRU cache quota (default 500 MB) across `<ROOT>/cache/<slug>/`.
pub fn enforce_quota(paths: &RootPaths, max_mb: u64) -> CacheStatusSummary {
    let cache_root = paths.cache_dir();
    if !cache_root.is_dir() {
        return CacheStatusSummary {
            cache_dir: cache_root.display().to_string(),
            entry_count: 0,
            total_bytes: 0,
            total_mb: 0.0,
            max_mb,
            evicted_entries: 0,
            evicted_bytes: 0,
        };
    }

    let limit_bytes = max_mb.saturating_mul(1024 * 1024);
    let mut entries: Vec<(PathBuf, u64, u64)> = Vec::new();
    if let Ok(rd) = fs::read_dir(&cache_root) {
        for e in rd.flatten() {
            let p = e.path();
            if p.is_dir() {
                let sz = dir_size_bytes(&p);
                let ts = entry_last_access(&p);
                entries.push((p, sz, ts));
            }
        }
    }

    // Sort oldest access first
    entries.sort_by_key(|(_, _, ts)| *ts);
    let mut total_bytes: u64 = entries.iter().map(|(_, sz, _)| *sz).sum();
    let mut evicted_entries = 0usize;
    let mut evicted_bytes = 0u64;
    let mut kept_count = entries.len();

    if limit_bytes > 0 {
        for (dir, sz, _) in &entries {
            if total_bytes <= limit_bytes {
                break;
            }
            if fs::remove_dir_all(dir).is_ok() {
                total_bytes = total_bytes.saturating_sub(*sz);
                evicted_bytes = evicted_bytes.saturating_add(*sz);
                evicted_entries += 1;
                kept_count = kept_count.saturating_sub(1);
            }
        }
    }

    CacheStatusSummary {
        cache_dir: cache_root.display().to_string(),
        entry_count: kept_count,
        total_bytes,
        total_mb: ((total_bytes as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
        max_mb,
        evicted_entries,
        evicted_bytes,
    }
}

pub fn clear_cache(paths: &RootPaths) -> Result<Value, AppError> {
    let cache_root = paths.cache_dir();
    let before = dir_size_bytes(&cache_root);
    let mut removed_entries = 0usize;
    if cache_root.is_dir() {
        if let Ok(rd) = fs::read_dir(&cache_root) {
            for e in rd.flatten() {
                let p = e.path();
                let res = if p.is_dir() {
                    fs::remove_dir_all(&p)
                } else {
                    fs::remove_file(&p)
                };
                if res.is_ok() {
                    removed_entries += 1;
                }
            }
        }
    }
    secure_dir(&cache_root)?;
    Ok(json!({
        "cache_dir": cache_root.display().to_string(),
        "removed_entries": removed_entries,
        "freed_bytes": before,
    }))
}
