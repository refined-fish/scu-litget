use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fs;
use std::path::Path;
use std::sync::OnceLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::auth::{ensure_scu_authenticated, is_interactive_tty, perform_login};
use crate::cache::{self, CachedL2Meta};
use crate::config::AppConfig;
use crate::identifiers::resolve_safe_export_path;
use crate::lifecycle::ensure_ready_for_fetch;
use crate::markdown::{parse_line_range, render_markdown_document_view, validate_clean_markdown};
use crate::metadata::resolve_paper_l1;
use crate::models::{make_ok, AccessPlan, AppError, AssetItem, PaperMetadata};
use crate::paths::{write_atomic, RootPaths};
use crate::webvpn::{
    build_carsi_wayfless_url, build_institutional_target_url, to_webvpn_url, CARSI_DS_URL,
    SCU_CARSI_ENTITY_ID,
};
use crate::worker_bridge::{has_desktop_gui, invoke_worker};

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Direct publisher URL used by the CARSI fallback. This intentionally mirrors
/// the `target_for_route` policy in metadata resolution: Elsevier PII pages are
/// always addressed on sciencedirect.com, everything else uses the landing URL.
fn direct_carsi_target(meta: &PaperMetadata) -> Option<String> {
    if let Some(pii) = meta.pii.as_deref() {
        return Some(format!(
            "https://www.sciencedirect.com/science/article/pii/{pii}"
        ));
    }
    meta.landing_url.clone()
}

pub fn split_csv(raw: Option<&str>) -> Vec<String> {
    raw.unwrap_or("")
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .collect()
}

fn text_next_commands(ident: &str, render_meta: &Value) -> Vec<String> {
    let mut cmds = Vec::new();
    if render_meta.get("outline").and_then(Value::as_bool) == Some(true) {
        if let Some(secs) = render_meta.get("sections").and_then(Value::as_array) {
            let pick = secs
                .iter()
                .find(|s| {
                    s.get("title")
                        .and_then(Value::as_str)
                        .map(|t| !t.eq_ignore_ascii_case("abstract"))
                        .unwrap_or(false)
                })
                .or_else(|| secs.first());
            if let Some(sec) = pick {
                let s_ln = sec.get("start_line").and_then(Value::as_u64).unwrap_or(1);
                let e_ln = sec
                    .get("end_line")
                    .and_then(Value::as_u64)
                    .unwrap_or(s_ln + 199)
                    .min(s_ln + 199);
                cmds.push(format!(
                    "scu-litget text \"{ident}\" --lines {s_ln}:{e_ln} --compact"
                ));
                if let Some(title) = sec.get("title").and_then(Value::as_str) {
                    cmds.push(format!(
                        "scu-litget text \"{ident}\" --sections \"{title}\" --compact"
                    ));
                }
            }
        }
        cmds.push(format!("scu-litget assets \"{ident}\" --compact"));
        return cmds;
    }

    if render_meta.get("has_more").and_then(Value::as_bool) == Some(true) {
        let end_ln = render_meta.get("end_line").and_then(Value::as_u64).unwrap_or(1);
        let total = render_meta
            .get("total_lines")
            .and_then(Value::as_u64)
            .unwrap_or(end_ln + 200);
        let ns = end_ln + 1;
        let ne = (ns + 199).min(total);
        cmds.push(format!(
            "scu-litget text \"{ident}\" --lines {ns}:{ne} --compact"
        ));
    }
    cmds
}

fn assets_next_commands(ident: &str, items: &[AssetItem]) -> Vec<String> {
    let mut cmds = Vec::new();
    if let Some(fig) = items.iter().find(|a| a.kind == "figure") {
        cmds.push(format!(
            "scu-litget assets \"{ident}\" --download --ids \"{}\" -o ./downloads --compact",
            fig.id
        ));
    }
    if items.iter().any(|a| a.kind == "supplement") {
        cmds.push(format!(
            "scu-litget assets \"{ident}\" --download --types supplements -o ./downloads --compact"
        ));
    }
    if items.iter().any(|a| a.kind == "pdf") {
        cmds.push(format!(
            "scu-litget pdf \"{ident}\" -o ./downloads --compact"
        ));
    }
    if items.len() > 1 {
        cmds.push(format!(
            "scu-litget assets \"{ident}\" --download --all -o ./downloads --compact"
        ));
    }
    cmds
}

async fn run_browser_action_with_auth_retry(
    paths: &RootPaths,
    config: &AppConfig,
    payload: Value,
    allow_auto_login: bool,
    headed: bool,
) -> Result<Value, AppError> {
    ensure_ready_for_fetch(paths, config).await?;
    let lock_timeout = Duration::from_secs_f64(config.browser.timeout_sec.clamp(5.0, 30.0));
    let _session_guard = paths.acquire_session_lock(lock_timeout)?;

    let interactive = is_interactive_tty();
    ensure_scu_authenticated(paths, config, allow_auto_login, interactive).await?;

    let mut req = payload.clone();
    // The worker capability-tests the headed launch itself: agent subprocesses are
    // non-interactive but may still own a usable desktop session, so TTY/GUI
    // heuristics must not decide this ahead of time. If the launch fails, the
    // worker converts the challenge into a fast `human_verification_required` exit.
    let can_fallback_headed = !headed;
    req["headed"] = json!(headed || !config.browser.headless);
    req["can_fallback_headed"] = json!(can_fallback_headed);
    req["challenge_wait_sec"] = json!(config.browser.challenge_wait_sec);
    req["timeout_sec"] = json!(config.browser.timeout_sec);

    // Headless attempt + one headed fallback (up to 120s of human time) can both
    // perform multiple navigations; keep enough headroom so the fallback window
    // is not killed before the human can finish.
    let worker_timeout = Duration::from_secs_f64(
        config.browser.timeout_sec * 4.0 + config.browser.challenge_wait_sec + 140.0,
    );

    match invoke_worker(paths, req.clone(), worker_timeout).await {
        Ok(v) => Ok(v),
        Err(AppError::AuthRequired { .. }) if allow_auto_login && config.login.auto => {
            let _ = fs::remove_file(paths.session_check_path());
            perform_login(paths, config, None, None, interactive, None).await?;
            invoke_worker(paths, req, worker_timeout).await
        }
        Err(e) => Err(e),
    }
}

pub fn resolve_effective_tier<'a>(
    from_cache: bool,
    source: &str,
    planned_channel: &'a str,
) -> &'a str {
    if from_cache {
        "cache"
    } else if source.starts_with("scu_carsi") {
        "carsi"
    } else if source.starts_with("scu_webvpn") {
        "webvpn"
    } else {
        planned_channel
    }
}

#[allow(clippy::too_many_arguments)]
pub async fn execute_text_l2(
    identifier: &str,
    paths: &RootPaths,
    config: &AppConfig,
    outline_flag: bool,
    lines_spec: Option<&str>,
    sections_raw: Option<&str>,
    full_flag: bool,
    max_chars: Option<usize>,
    export_dir: Option<&str>,
    refresh: bool,
    headed: bool,
    allow_auto_login: bool,
) -> Result<Value, AppError> {
    if lines_spec.is_some() && sections_raw.is_some() {
        return Err(AppError::input(
            "`--lines` 与 `--sections` 不能同时指定；请按行号区间或按章节标题择一切片。",
        ));
    }
    if full_flag && (outline_flag || lines_spec.is_some() || sections_raw.is_some()) {
        return Err(AppError::input(
            "`--full` 用于读取整篇全文，不能与 `--outline`、`--lines` 或 `--sections` 同时指定。",
        ));
    }
    if outline_flag && lines_spec.is_some() {
        return Err(AppError::input("`--outline` 与 `--lines` 不能同时指定。"));
    }
    if let Some(sp) = lines_spec {
        parse_line_range(sp, 1_000_000_000)?;
    }

    let sections = split_csv(sections_raw);
    let effective_outline = outline_flag || !(full_flag || !sections.is_empty() || lines_spec.is_some());

    let (l1, _) = resolve_paper_l1(identifier, paths, config, refresh).await?;
    let slug = &l1.canonical_slug;
    let ident_for_next = l1.metadata.doi.as_deref().unwrap_or(identifier);

    let (full_md, l2_meta, from_cache) = if !refresh {
        if let Some((cached_md, cached_meta)) = cache::load_l2(paths, slug) {
            (cached_md, cached_meta, true)
        } else {
            fetch_and_cache_l2(paths, config, slug, &l1.metadata, &l1.access_plan, headed, allow_auto_login).await?
        }
    } else {
        fetch_and_cache_l2(paths, config, slug, &l1.metadata, &l1.access_plan, headed, allow_auto_login).await?
    };

    let sec_opt = if sections.is_empty() {
        None
    } else {
        Some(sections.as_slice())
    };
    let (rendered_md, render_meta) = render_markdown_document_view(
        &full_md,
        &l2_meta.source,
        &l2_meta.title,
        l2_meta.page_count,
        effective_outline,
        sec_opt,
        lines_spec,
        max_chars,
        &l2_meta.url,
        from_cache,
    )?;

    let exported_path = if let Some(out_dir_str) = export_dir.filter(|s| !s.trim().is_empty()) {
        let out_dir = crate::paths::expand_tilde(out_dir_str);
        let safe_path = resolve_safe_export_path(&out_dir, &format!("{slug}.md"))?;
        let to_write = if full_flag || (!effective_outline && lines_spec.is_none() && sections.is_empty()) {
            &full_md
        } else {
            &rendered_md
        };
        write_atomic(&safe_path, to_write.as_bytes())?;
        Some(safe_path.display().to_string())
    } else {
        None
    };

    let next_cmds = text_next_commands(ident_for_next, &render_meta);
    let effective_tier = resolve_effective_tier(
        from_cache,
        &l2_meta.source,
        &l1.access_plan.scu_channel,
    );
    Ok(make_ok(
        json!({
            "canonical_slug": slug,
            "tier": effective_tier,
            "source": l2_meta.source,
            "exported_markdown_path": exported_path,
            "content": rendered_md,
            "render": render_meta,
            "metadata": l1.metadata,
        }),
        if next_cmds.is_empty() {
            None
        } else {
            Some(json!({ "next_commands": next_cmds }))
        },
    ))
}

async fn fetch_and_cache_l2(
    paths: &RootPaths,
    config: &AppConfig,
    slug: &str,
    meta: &PaperMetadata,
    plan: &AccessPlan,
    headed: bool,
    allow_auto_login: bool,
) -> Result<(String, CachedL2Meta, bool), AppError> {
    let target_url = build_institutional_target_url(meta, plan)?;
    let payload = json!({
        "action": "fetch_text",
        "target_url": target_url,
        "carsi_wayfless_url": plan.carsi_sso_url,
        "scu_channel": plan.scu_channel,
        "doi": meta.doi,
        "pii": meta.pii,
        "title": meta.title,
        "abstract": meta.abstract_text,
        "carsi_target_url": direct_carsi_target(meta),
    });

    let resp =
        run_browser_action_with_auth_retry(paths, config, payload, allow_auto_login, headed).await?;
    let md = resp
        .get("markdown")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    validate_clean_markdown(&md)?;

    let l2_meta = CachedL2Meta {
        cached_at: now_secs(),
        source: resp
            .get("source")
            .and_then(Value::as_str)
            .unwrap_or("scu_html")
            .to_string(),
        page_count: resp.get("page_count").and_then(Value::as_u64).unwrap_or(0) as usize,
        url: resp
            .get("url")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        title: meta.title.clone(),
    };
    cache::save_l2(paths, slug, &md, &l2_meta, config.cache.max_mb)?;
    Ok((md, l2_meta, false))
}

// --------------------------------------------------------------------------- L3 Asset Filtering & Export

pub fn normalize_asset_types(types: &[String]) -> Result<HashSet<String>, AppError> {
    let mut allowed = HashSet::new();
    for raw in types {
        let mapped = match raw.trim().to_lowercase().as_str() {
            "pdf" | "pdfs" => "pdf",
            "figure" | "figures" => "figure",
            "supplement" | "supplements" => "supplement",
            "table" | "tables" => "table",
            other => {
                return Err(AppError::input(format!(
                    "不支持的 `--types` 值 '{other}'；可选值：pdf, figures, supplements, tables。"
                )));
            }
        };
        allowed.insert(mapped.to_string());
    }
    Ok(allowed)
}

pub fn match_asset_name_term(term: &str, item: &AssetItem) -> bool {
    let low_t = term.trim().to_lowercase();
    if low_t.is_empty() {
        return false;
    }
    let low_id = item.id.to_lowercase();
    let low_name = item.name.to_lowercase();
    let low_stem = Path::new(&item.name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_lowercase();
    let low_label = item.label.to_lowercase();

    if low_t == low_id || low_t == low_name || low_t == low_stem || low_t == low_label {
        return true;
    }

    static FIG_Q_RE: OnceLock<Regex> = OnceLock::new();
    let fig_q = FIG_Q_RE
        .get_or_init(|| Regex::new(r"(?i)^(?:fig\.?|figure|图)\s*(\d+[a-z]?)$").unwrap());
    if let Some(cap) = fig_q.captures(&low_t) {
        let num = cap[1].to_lowercase();
        if low_id == format!("fig-{num}") {
            return true;
        }
        if low_label.starts_with("extended data") || low_label.starts_with("supplementary") {
            return false;
        }
        // Boundary-safe number check (`Figure 1` != `Figure 11`)
        let prefix_re =
            Regex::new(&format!(r"(?i)\b(?:fig(?:ure)?\.?|图)\s*{}", regex::escape(&num))).unwrap();
        if let Some(m) = prefix_re.find(&item.label) {
            let rest = &item.label[m.end()..];
            if !rest
                .chars()
                .next()
                .map(|c| c.is_ascii_alphanumeric())
                .unwrap_or(false)
            {
                return true;
            }
        }
        return false;
    }

    if low_t.chars().last().map(|c| c.is_ascii_digit()).unwrap_or(false) {
        for hay in [&low_id, &low_label, &low_name] {
            if let Some(pos) = hay.find(&low_t) {
                let after = &hay[pos + low_t.len()..];
                if !after.chars().next().map(|c| c.is_ascii_digit()).unwrap_or(false) {
                    return true;
                }
            }
        }
        return false;
    }

    let combined = format!("{low_id} {low_name} {low_label}");
    combined.contains(&low_t)
}

pub fn filter_assets(
    items: &[AssetItem],
    types: &[String],
    ids: &[String],
    names: &[String],
) -> Result<Vec<AssetItem>, AppError> {
    let allowed_kinds = normalize_asset_types(types)?;
    let id_set: HashSet<String> = ids.iter().map(|s| s.to_lowercase()).collect();

    let mut out = Vec::new();
    for item in items {
        if !allowed_kinds.is_empty() && !allowed_kinds.contains(&item.kind.to_lowercase()) {
            continue;
        }
        if !id_set.is_empty() {
            let stem = Path::new(&item.name)
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_lowercase();
            if !id_set.contains(&item.id.to_lowercase())
                && !id_set.contains(&item.name.to_lowercase())
                && !id_set.contains(&stem)
            {
                continue;
            }
        }
        if !names.is_empty() && !names.iter().any(|nt| match_asset_name_term(nt, item)) {
            continue;
        }
        out.push(item.clone());
    }
    Ok(out)
}

async fn load_or_probe_l3(
    paths: &RootPaths,
    config: &AppConfig,
    slug: &str,
    meta: &PaperMetadata,
    plan: &AccessPlan,
    refresh: bool,
    headed: bool,
    allow_auto_login: bool,
) -> Result<(Vec<AssetItem>, String, bool), AppError> {
    if !refresh {
        if let Some(hit) = cache::load_l3(paths, slug) {
            return Ok((hit.assets, hit.referer_url, true));
        }
    }
    let target_url = build_institutional_target_url(meta, plan)?;
    let payload = json!({
        "action": "probe_assets",
        "target_url": target_url,
        "carsi_wayfless_url": plan.carsi_sso_url,
        "scu_channel": plan.scu_channel,
        "doi": meta.doi,
        "pii": meta.pii,
        "carsi_target_url": direct_carsi_target(meta),
    });
    let resp =
        run_browser_action_with_auth_retry(paths, config, payload, allow_auto_login, headed).await?;
    let referer = resp
        .get("referer_url")
        .and_then(Value::as_str)
        .unwrap_or(&target_url)
        .to_string();
    let items: Vec<AssetItem> = resp
        .get("assets")
        .cloned()
        .and_then(|v| serde_json::from_value(v).ok())
        .unwrap_or_default();
    cache::save_l3(paths, slug, &referer, &items, config.cache.max_mb)?;
    Ok((items, referer, false))
}

#[allow(clippy::too_many_arguments)]
pub async fn execute_assets_l3(
    identifier: &str,
    paths: &RootPaths,
    config: &AppConfig,
    download_mode: bool,
    download_all: bool,
    ids_raw: Option<&str>,
    types_raw: Option<&str>,
    names_raw: Option<&str>,
    output_dir: Option<&str>,
    refresh: bool,
    headed: bool,
    allow_auto_login: bool,
) -> Result<Value, AppError> {
    let ids = split_csv(ids_raw);
    let types = split_csv(types_raw);
    let names = split_csv(names_raw);
    normalize_asset_types(&types)?;

    if download_all && (!ids.is_empty() || !types.is_empty() || !names.is_empty()) {
        return Err(AppError::input(
            "`--all` 用于导出全部探测到的资产，不能与 `--ids`、`--types` 或 `--names` 筛选参数同时指定。",
        ));
    }

    if download_mode && !download_all && ids.is_empty() && types.is_empty() && names.is_empty() {
        return Err(AppError::input_with_hint(
            "L3 导出模式（`--download`）须指定筛选条件（`--ids` / `--types` / `--names`），或使用 `--all` 导出全部资产。",
            "按需导出示例：`scu-litget assets \"<标识符>\" --download --ids \"fig-1,supp-1\" -o ./downloads`；全部导出示例：`scu-litget assets \"<标识符>\" --download --all -o ./downloads`。",
        ));
    }

    let (l1, _) = resolve_paper_l1(identifier, paths, config, refresh).await?;
    let slug = &l1.canonical_slug;
    let ident_for_next = l1.metadata.doi.as_deref().unwrap_or(identifier);

    let (all_assets, referer_url, from_cache) = load_or_probe_l3(
        paths,
        config,
        slug,
        &l1.metadata,
        &l1.access_plan,
        refresh,
        headed,
        allow_auto_login,
    )
    .await?;

    let matched = if ids.is_empty() && types.is_empty() && names.is_empty() {
        all_assets.clone()
    } else {
        filter_assets(&all_assets, &types, &ids, &names)?
    };

    if !download_mode {
        let next_cmds = assets_next_commands(ident_for_next, &matched);
        return Ok(make_ok(
            json!({
                "mode": "probe",
                "canonical_slug": slug,
                "cached": from_cache,
                "total": matched.len(),
                "pdf": matched.iter().filter(|a| a.kind == "pdf").collect::<Vec<_>>(),
                "figures": matched.iter().filter(|a| a.kind == "figure").collect::<Vec<_>>(),
                "supplements": matched.iter().filter(|a| a.kind == "supplement").collect::<Vec<_>>(),
                "other": matched.iter().filter(|a| !matches!(a.kind.as_str(), "pdf" | "figure" | "supplement")).collect::<Vec<_>>(),
                "metadata": l1.metadata,
            }),
            if next_cmds.is_empty() {
                None
            } else {
                Some(json!({ "next_commands": next_cmds }))
            },
        ));
    }

    let out_dir = config.resolve_output_dir(output_dir);
    if matched.is_empty() {
        return Ok(make_ok(
            json!({
                "mode": "download",
                "canonical_slug": slug,
                "output_dir": out_dir.display().to_string(),
                "requested_count": 0,
                "downloaded": [],
                "failed": [],
                "metadata": l1.metadata,
            }),
            None,
        ));
    }

    let mut targets_json = Vec::new();
    for item in &matched {
        let fname = if item.kind == "pdf" {
            format!("{slug}.pdf")
        } else {
            item.name.clone()
        };
        let safe_dest = resolve_safe_export_path(&out_dir, &fname)?;
        targets_json.push(json!({
            "id": item.id,
            "kind": item.kind,
            "name": item.name,
            "label": item.label,
            "url": item.url,
            "source": item.source,
            "dest_path": safe_dest.display().to_string(),
        }));
    }

    let target_url = build_institutional_target_url(&l1.metadata, &l1.access_plan)?;
    let dl_payload = json!({
        "action": "download_assets",
        "target_url": target_url,
        "referer_url": referer_url,
        "carsi_wayfless_url": l1.access_plan.carsi_sso_url,
        "scu_channel": l1.access_plan.scu_channel,
        "doi": l1.metadata.doi,
        "pii": l1.metadata.pii,
        "carsi_target_url": direct_carsi_target(&l1.metadata),
        "targets": targets_json,
    });
    let resp =
        run_browser_action_with_auth_retry(paths, config, dl_payload, allow_auto_login, headed)
            .await?;

    Ok(make_ok(
        json!({
            "mode": "download",
            "canonical_slug": slug,
            "output_dir": fs::canonicalize(&out_dir).unwrap_or(out_dir).display().to_string(),
            "requested_count": matched.len(),
            "downloaded": resp.get("downloaded").cloned().unwrap_or_else(|| json!([])),
            "failed": resp.get("failed").cloned().unwrap_or_else(|| json!([])),
            "metadata": l1.metadata,
        }),
        None,
    ))
}

pub async fn execute_pdf_l3(
    identifier: &str,
    paths: &RootPaths,
    config: &AppConfig,
    output_dir: Option<&str>,
    refresh: bool,
    headed: bool,
    allow_auto_login: bool,
) -> Result<Value, AppError> {
    let (l1, _) = resolve_paper_l1(identifier, paths, config, refresh).await?;
    let slug = &l1.canonical_slug;
    let out_dir = config.resolve_output_dir(output_dir);
    let safe_pdf_path = resolve_safe_export_path(&out_dir, &format!("{slug}.pdf"))?;

    if !refresh && safe_pdf_path.is_file() {
        if let Ok(head) = fs::read(&safe_pdf_path) {
            if head.len() > 512 && head[..head.len().min(1024)].windows(5).any(|w| w == b"%PDF-") {
                return Ok(make_ok(
                    json!({
                        "pdf_path": safe_pdf_path.display().to_string(),
                        "size_bytes": head.len(),
                        "source": "target_existing_valid_pdf",
                        "canonical_slug": slug,
                        "metadata": l1.metadata,
                    }),
                    None,
                ));
            }
        }
    }

    let target_url = build_institutional_target_url(&l1.metadata, &l1.access_plan)?;
    let dl_payload = json!({
        "action": "download_assets",
        "target_url": target_url,
        "referer_url": target_url,
        "carsi_wayfless_url": l1.access_plan.carsi_sso_url,
        "scu_channel": l1.access_plan.scu_channel,
        "doi": l1.metadata.doi,
        "pii": l1.metadata.pii,
        "carsi_target_url": direct_carsi_target(&l1.metadata),
        "targets": [{
            "id": "pdf-main",
            "kind": "pdf",
            "name": format!("{slug}.pdf"),
            "label": "Article PDF",
            "dest_path": safe_pdf_path.display().to_string(),
        }],
    });

    let resp =
        run_browser_action_with_auth_retry(paths, config, dl_payload, allow_auto_login, headed)
            .await?;
    let first = resp
        .get("downloaded")
        .and_then(Value::as_array)
        .and_then(|a| a.first())
        .cloned()
        .ok_or_else(|| AppError::service("未能从目标页面下载到校验有效的原版 PDF。"))?;

    Ok(make_ok(
        json!({
            "pdf_path": first.get("local_path"),
            "url": first.get("url"),
            "page_count": first.get("page_count"),
            "size_bytes": first.get("size_bytes"),
            "source": first.get("source"),
            "canonical_slug": slug,
            "access_plan": l1.access_plan,
            "metadata": l1.metadata,
        }),
        None,
    ))
}

pub async fn execute_open_browser(
    identifier: &str,
    paths: &RootPaths,
    config: &AppConfig,
    force_webvpn: bool,
    force_carsi: bool,
) -> Result<Value, AppError> {
    if !has_desktop_gui() {
        return Err(AppError::Environment {
            kind: "gui_unavailable",
            message: "`scu-litget open` 需要桌面图形环境来打开可见浏览器窗口。".to_string(),
            hint: Some("请在带图形界面的电脑上执行该命令；若检测有误可设置 SCU_LITGET_GUI=1。".to_string()),
            details: None,
        });
    }

    let (l1, _) = resolve_paper_l1(identifier, paths, config, false).await?;
    let (target, channel) = if force_carsi {
        let raw = l1
            .metadata
            .landing_url
            .clone()
            .or_else(|| l1.metadata.doi.as_ref().map(|d| format!("https://doi.org/{d}")))
            .unwrap_or_else(|| CARSI_DS_URL.to_string());
        let sso = l1
            .access_plan
            .carsi_sso_url
            .clone()
            .or_else(|| build_carsi_wayfless_url(&raw, SCU_CARSI_ENTITY_ID))
            .unwrap_or(raw);
        (sso, "carsi".to_string())
    } else if force_webvpn {
        let raw = if let Some(pii) = l1.metadata.pii.as_deref() {
            format!("https://www.sciencedirect.com/science/article/pii/{pii}")
        } else {
            l1.metadata
                .landing_url
                .clone()
                .or_else(|| l1.metadata.doi.as_ref().map(|d| format!("https://doi.org/{d}")))
                .ok_or_else(|| AppError::input("无法确定目标文献 URL。"))?
        };
        (to_webvpn_url(&raw)?, "webvpn".to_string())
    } else {
        let built = build_institutional_target_url(&l1.metadata, &l1.access_plan)?;
        let url_out = if l1.access_plan.scu_channel == "carsi" {
            l1.access_plan.carsi_sso_url.clone().unwrap_or(built)
        } else {
            built
        };
        (url_out, l1.access_plan.scu_channel.clone())
    };

    let payload = json!({
        "action": "open_browser",
        "target_url": target,
        "scu_channel": channel,
        "publisher_domain": l1.metadata.publisher_domain,
    });
    let resp = run_browser_action_with_auth_retry(paths, config, payload, true, true).await?;
    Ok(make_ok(
        json!({
            "opened_url": resp.get("opened_url"),
            "channel": resp.get("channel"),
            "storage_state_updated": paths.storage_state_path().is_file(),
        }),
        None,
    ))
}
