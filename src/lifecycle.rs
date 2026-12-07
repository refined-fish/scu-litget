use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::auth::{
    auth_hint_for_reason, get_auth_status, is_interactive_tty, perform_login, prompt_stderr,
    read_password_from_stdin_or_tty,
};
use crate::cache;
use crate::config::{load_credentials, save_encrypted_credentials, AppConfig, CredentialStatus};
use crate::models::{make_ok, mask_username, AppError};
use crate::paths::{expand_tilde, secure_dir, user_home_dir, write_atomic, RootPaths};
use crate::worker_bridge::{
    check_or_install_browser_sync, detect_host_prerequisites, embedded_worker_sha256,
    is_runtime_ready, provision_private_runtime, LOCKED_CLOAKBROWSER_VER, LOCKED_PLAYWRIGHT_VER,
};

pub const EMBEDDED_SKILL_MD: &str = include_str!("../skill/scu-litget/SKILL.md");
pub const SKILL_NAME: &str = "scu-litget";
pub const PATH_ANCHOR_START: &str = "# >>> scu-litget >>>";
pub const PATH_ANCHOR_END: &str = "# <<< scu-litget <<<";

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct RecordedExternalFile {
    pub path: String,
    pub sha256: String,
    pub kind: String, // "skill" | "shim"
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct RecordedPathInjection {
    pub target: String, // "HKCU\\Environment\\Path" or "~/.bashrc" etc.
    pub entry: String,
    pub anchor: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ComponentVersions {
    pub cli_version: String,
    pub worker_sha256: String,
    pub browser_engine: String,
    pub playwright: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ExternalManifest {
    pub app: String,
    pub updated_at: u64,
    pub root_dir: String,
    pub components: ComponentVersions,
    #[serde(default)]
    pub external_files: Vec<RecordedExternalFile>,
    #[serde(default)]
    pub path_injections: Vec<RecordedPathInjection>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct OnboardingRecord {
    pub status: String, // "completed" | "skipped"
    pub updated_at: u64,
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn sha256_bytes(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    hex::encode(h.finalize())
}

pub fn sha256_file(path: &Path) -> Option<String> {
    let bytes = fs::read(path).ok()?;
    Some(sha256_bytes(&bytes))
}

pub fn load_manifest(paths: &RootPaths) -> ExternalManifest {
    let p = paths.manifest_path();
    if let Ok(raw) = fs::read_to_string(&p) {
        if let Ok(m) = serde_json::from_str::<ExternalManifest>(&raw) {
            return m;
        }
    }
    ExternalManifest {
        app: SKILL_NAME.to_string(),
        updated_at: now_secs(),
        root_dir: paths.root.display().to_string(),
        components: current_component_versions(),
        external_files: Vec::new(),
        path_injections: Vec::new(),
    }
}

pub fn current_component_versions() -> ComponentVersions {
    ComponentVersions {
        cli_version: env!("CARGO_PKG_VERSION").to_string(),
        worker_sha256: embedded_worker_sha256(),
        browser_engine: LOCKED_CLOAKBROWSER_VER.to_string(),
        playwright: LOCKED_PLAYWRIGHT_VER.to_string(),
    }
}

pub fn save_manifest(paths: &RootPaths, manifest: &mut ExternalManifest) -> Result<(), AppError> {
    manifest.app = SKILL_NAME.to_string();
    manifest.updated_at = now_secs();
    manifest.root_dir = paths.root.display().to_string();
    manifest.components = current_component_versions();
    let bytes = serde_json::to_vec_pretty(manifest)
        .map_err(|e| AppError::config(format!("序列化 manifest.json 失败：{e}")))?;
    write_atomic(&paths.manifest_path(), &bytes)
}

fn upsert_external_file(manifest: &mut ExternalManifest, path: &Path, sha256: String, kind: &str) {
    let p_str = path.display().to_string();
    if let Some(existing) = manifest.external_files.iter_mut().find(|f| f.path == p_str) {
        existing.sha256 = sha256;
        existing.kind = kind.to_string();
    } else {
        manifest.external_files.push(RecordedExternalFile {
            path: p_str,
            sha256,
            kind: kind.to_string(),
        });
    }
}

fn upsert_path_injection(
    manifest: &mut ExternalManifest,
    target: &str,
    entry: &str,
    anchor: &str,
) {
    if !manifest
        .path_injections
        .iter()
        .any(|p| p.target == target && p.entry == entry)
    {
        manifest.path_injections.push(RecordedPathInjection {
            target: target.to_string(),
            entry: entry.to_string(),
            anchor: anchor.to_string(),
        });
    }
}

/// Clean up stale `scu-litget.old.exe` left behind by a previous Windows in-place `upgrade`.
pub fn cleanup_stale_old_binary(paths: &RootPaths) {
    let old_exe = paths.bin_dir().join("scu-litget.old.exe");
    if old_exe.is_file() {
        let _ = fs::remove_file(old_exe);
    }
    if !paths.is_custom_override {
        if let Some(home) = user_home_dir() {
            let old_shim = home.join(".local").join("bin").join("scu-litget.old.exe");
            if old_shim.is_file() {
                let _ = fs::remove_file(old_shim);
            }
        }
    }
}

pub fn default_skill_target_dir(paths: &RootPaths, custom_dir: Option<&str>) -> Result<PathBuf, AppError> {
    if let Some(c) = custom_dir.filter(|s| !s.trim().is_empty()) {
        let p = expand_tilde(c);
        if p.file_name().and_then(|s| s.to_str()) == Some(SKILL_NAME) {
            return Ok(p);
        }
        return Ok(p.join(SKILL_NAME));
    }
    if let Ok(env_skill) = env::var("SCU_LITGET_SKILL_DIR") {
        if !env_skill.trim().is_empty() {
            let p = expand_tilde(&env_skill);
            if p.file_name().and_then(|s| s.to_str()) == Some(SKILL_NAME) {
                return Ok(p);
            }
            return Ok(p.join(SKILL_NAME));
        }
    }
    if paths.is_custom_override {
        // In isolated test sandboxes without SCU_LITGET_SKILL_DIR, keep skill target inside test home sibling
        return Ok(paths.root.join("external_test_skills").join(SKILL_NAME));
    }
    let home = user_home_dir().ok_or_else(|| AppError::config("无法定位用户主目录以部署 Skill。"))?;
    Ok(home.join(".agents").join("skills").join(SKILL_NAME))
}

pub fn install_managed_skill(
    paths: &RootPaths,
    custom_dir: Option<&str>,
) -> Result<Value, AppError> {
    let target_dir = default_skill_target_dir(paths, custom_dir)?;
    fs::create_dir_all(&target_dir)
        .map_err(|e| AppError::config(format!("创建 Skill 目录 {} 失败：{e}", target_dir.display())))?;

    let skill_file = target_dir.join("SKILL.md");
    let expected_sha = sha256_bytes(EMBEDDED_SKILL_MD.as_bytes());
    let current_sha = sha256_file(&skill_file);

    if current_sha.as_deref() != Some(expected_sha.as_str()) {
        write_atomic(&skill_file, EMBEDDED_SKILL_MD.as_bytes())?;
    }

    let mut manifest = load_manifest(paths);
    upsert_external_file(&mut manifest, &skill_file, expected_sha.clone(), "skill");
    save_manifest(paths, &mut manifest)?;

    Ok(json!({
        "skill_path": skill_file.display().to_string(),
        "sha256": expected_sha,
        "recorded_in_manifest": paths.manifest_path().display().to_string(),
    }))
}

pub fn uninstall_managed_skill(
    paths: &RootPaths,
    custom_dir: Option<&str>,
) -> Result<Value, AppError> {
    let mut manifest = load_manifest(paths);
    let mut removed = Vec::new();

    if let Some(c) = custom_dir.filter(|s| !s.trim().is_empty()) {
        let dir = default_skill_target_dir(paths, Some(c))?;
        let sf = dir.join("SKILL.md");
        if sf.is_file() && fs::remove_file(&sf).is_ok() {
            removed.push(sf.display().to_string());
        }
        let _ = fs::remove_dir(&dir);
        manifest.external_files.retain(|f| f.path != sf.display().to_string());
    } else {
        let mut rest = Vec::new();
        for f in manifest.external_files.drain(..) {
            if f.kind == "skill" {
                let p = PathBuf::from(&f.path);
                if p.is_file() {
                    let _ = fs::remove_file(&p);
                    removed.push(f.path.clone());
                }
                if let Some(parent) = p.parent() {
                    let _ = fs::remove_dir(parent);
                }
            } else {
                rest.push(f);
            }
        }
        manifest.external_files = rest;
    }

    if paths.manifest_path().is_file() {
        save_manifest(paths, &mut manifest)?;
    }
    Ok(json!({ "removed": removed }))
}

// --------------------------------------------------------------------------- Self-Installation & Entry Shims

pub fn install_binary_and_path(
    paths: &RootPaths,
    source_binary: Option<&Path>,
    inject_user_path: bool,
) -> Result<Value, AppError> {
    paths.ensure_base_dirs()?;
    secure_dir(&paths.bin_dir())?;

    let src_exe = match source_binary {
        Some(p) => p.to_path_buf(),
        None => env::current_exe()
            .map_err(|e| AppError::config(format!("无法定位当前可执行文件路径：{e}")))?,
    };
    let dst_exe = paths.main_binary_path();

    let same_file = fs::canonicalize(&src_exe).ok() == fs::canonicalize(&dst_exe).ok();
    if !same_file {
        if cfg!(windows) && dst_exe.is_file() {
            let old_exe = paths.bin_dir().join("scu-litget.old.exe");
            let _ = fs::remove_file(&old_exe);
            let _ = fs::rename(&dst_exe, &old_exe);
        }
        fs::copy(&src_exe, &dst_exe).map_err(|e| {
            AppError::config(format!(
                "复制主程序至 {} 失败：{e}",
                dst_exe.display()
            ))
        })?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&dst_exe, fs::Permissions::from_mode(0o755));
        }
    }

    let mut manifest = load_manifest(paths);

    // Optional ~/.local/bin shim/symlink when operating in real user home (never touch outside sandbox in tests)
    let mut shim_installed: Option<String> = None;
    if !paths.is_custom_override {
        if let Some(home) = user_home_dir() {
            let local_bin = home.join(".local").join("bin");
            let _ = fs::create_dir_all(&local_bin);
            let shim_name = if cfg!(windows) {
                "scu-litget.exe"
            } else {
                "scu-litget"
            };
            let shim_path = local_bin.join(shim_name);
            if fs::canonicalize(&shim_path).ok() != fs::canonicalize(&dst_exe).ok() {
                // Remove old uv-tool wrapper or stale symlink if present
                #[cfg(unix)]
                {
                    let _ = fs::remove_file(&shim_path);
                    let _ = std::os::unix::fs::symlink(&dst_exe, &shim_path);
                }
                #[cfg(windows)]
                {
                    if shim_path.is_file() && fs::remove_file(&shim_path).is_err() {
                        let old_shim = local_bin.join("scu-litget.old.exe");
                        let _ = fs::remove_file(&old_shim);
                        let _ = fs::rename(&shim_path, &old_shim);
                    }
                    let _ = fs::copy(&dst_exe, &shim_path);
                }
            }
            if let Some(sha) = sha256_file(&shim_path) {
                upsert_external_file(&mut manifest, &shim_path, sha, "shim");
                shim_installed = Some(shim_path.display().to_string());
            }
        }
    }

    if inject_user_path && !paths.is_custom_override {
        inject_bin_into_user_path(paths, &mut manifest);
    }

    save_manifest(paths, &mut manifest)?;
    Ok(json!({
        "binary_path": dst_exe.display().to_string(),
        "shim_path": shim_installed,
        "manifest_path": paths.manifest_path().display().to_string(),
    }))
}

fn inject_bin_into_user_path(paths: &RootPaths, manifest: &mut ExternalManifest) {
    let bin_str = paths.bin_dir().display().to_string();

    #[cfg(windows)]
    {
        let ps_script = format!(
            r#"$b = '{}'; $cur = [Environment]::GetEnvironmentVariable('Path', 'User'); if (-not $cur) {{ $cur = '' }}; $parts = $cur -split ';' | Where-Object {{ $_ -ne '' }}; if ($parts -notcontains $b) {{ $new = ($parts + $b) -join ';'; [Environment]::SetEnvironmentVariable('Path', $new, 'User'); Write-Output 'ADDED' }}"#,
            bin_str.replace('\'', "''")
        );
        if let Ok(out) = Command::new("powershell")
            .args(["-NoProfile", "-NonInteractive", "-Command", &ps_script])
            .output()
        {
            if String::from_utf8_lossy(&out.stdout).contains("ADDED") {
                upsert_path_injection(
                    manifest,
                    r"HKCU\Environment\Path",
                    &bin_str,
                    "windows_user_path_entry",
                );
            }
        }
    }

    #[cfg(not(windows))]
    {
        if let Some(home) = user_home_dir() {
            let block = format!(
                "\n{PATH_ANCHOR_START}\nexport PATH=\"{}:$PATH\"\n{PATH_ANCHOR_END}\n",
                bin_str
            );
            for rc_name in [".profile", ".bashrc", ".zshrc"] {
                let rc = home.join(rc_name);
                if rc.is_file() || rc_name == ".profile" {
                    let existing = fs::read_to_string(&rc).unwrap_or_default();
                    if !existing.contains(PATH_ANCHOR_START) {
                        let mut updated = existing;
                        updated.push_str(&block);
                        if write_atomic(&rc, updated.as_bytes()).is_ok() {
                            upsert_path_injection(
                                manifest,
                                &rc.display().to_string(),
                                &bin_str,
                                PATH_ANCHOR_START,
                            );
                        }
                    }
                }
            }
        }
    }
}

fn rollback_path_injections(manifest: &ExternalManifest) {
    for inj in &manifest.path_injections {
        #[cfg(windows)]
        if inj.target.eq_ignore_ascii_case(r"HKCU\Environment\Path") {
            let ps_script = format!(
                r#"$b = '{}'; $cur = [Environment]::GetEnvironmentVariable('Path', 'User'); if ($cur) {{ $parts = $cur -split ';' | Where-Object {{ $_ -ne '' -and $_.TrimEnd('\') -ne $b.TrimEnd('\') }}; [Environment]::SetEnvironmentVariable('Path', ($parts -join ';'), 'User') }}"#,
                inj.entry.replace('\'', "''")
            );
            let _ = Command::new("powershell")
                .args(["-NoProfile", "-NonInteractive", "-Command", &ps_script])
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
            continue;
        }

        let rc_path = PathBuf::from(&inj.target);
        if rc_path.is_file() {
            if let Ok(content) = fs::read_to_string(&rc_path) {
                if let (Some(s_idx), Some(e_idx)) =
                    (content.find(PATH_ANCHOR_START), content.find(PATH_ANCHOR_END))
                {
                    if e_idx >= s_idx {
                        let mut cleaned = String::new();
                        cleaned.push_str(content[..s_idx].trim_end_matches('\n'));
                        let tail = &content[e_idx + PATH_ANCHOR_END.len()..];
                        if !cleaned.is_empty() && !tail.starts_with('\n') {
                            cleaned.push('\n');
                        }
                        cleaned.push_str(tail);
                        let _ = write_atomic(&rc_path, cleaned.as_bytes());
                    }
                }
            }
        }
    }
}

// --------------------------------------------------------------------------- Onboarding & Init

fn read_onboarding(paths: &RootPaths) -> Option<OnboardingRecord> {
    fs::read_to_string(paths.onboarding_path())
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
}

pub fn save_onboarding(paths: &RootPaths, status: &str) {
    let rec = OnboardingRecord {
        status: status.to_string(),
        updated_at: now_secs(),
    };
    if let Ok(bytes) = serde_json::to_vec_pretty(&rec) {
        let _ = write_atomic(&paths.onboarding_path(), &bytes);
    }
}

/// Gate executed before any fetch/open operation:
/// - Interactive TTY with `skipped` onboarding and missing credentials -> re-enter credential prompt!
/// - Non-interactive (Agent/pipe) when runtime or credentials are missing -> fail fast in 0ms with exit code 2!
pub async fn ensure_ready_for_fetch(paths: &RootPaths, config: &AppConfig) -> Result<(), AppError> {
    let (_, cred_status) = load_credentials(paths, None);
    let has_creds = matches!(cred_status, CredentialStatus::Configured { .. });
    let has_session = paths.storage_state_path().is_file();
    let runtime_ok = is_runtime_ready(paths);

    if !is_interactive_tty() {
        if !runtime_ok {
            return Err(AppError::AuthRequired {
                kind: "init_required",
                reason: "runtime_uninitialized".to_string(),
                message: "私有运行时或专用浏览器内核尚未初始化，非交互环境已立即快速失败。".to_string(),
                hint: Some("请先由用户在终端运行 `scu-litget init` 完成初始化。".to_string()),
                retry_after_sec: None,
            });
        }
        if !has_creds && !has_session {
            return Err(AppError::AuthRequired {
                kind: "init_required",
                reason: "credentials_missing".to_string(),
                message: "机构凭据未配置且无有效会话，非交互环境已立即快速失败。".to_string(),
                hint: Some(auth_hint_for_reason("credentials_missing")),
                retry_after_sec: None,
            });
        }
        return Ok(());
    }

    // Interactive TTY: if previously skipped (or never run) and credentials are still missing, re-enter onboarding
    if !has_creds && !has_session {
        eprintln!("[scu-litget] 检测到尚未配置四川大学机构凭据（回车可直接跳过本次引导）。");
        let u = prompt_stderr("学工号（回车跳过）: ")?;
        if u.is_empty() {
            save_onboarding(paths, "skipped");
        } else {
            let p = read_password_from_stdin_or_tty(false, "密码: ")?;
            save_encrypted_credentials(paths, &u, &p, None)?;
            save_onboarding(paths, "completed");
            let _ = perform_login(paths, config, None, None, true, Some(false)).await;
        }
    }
    if !runtime_ok {
        provision_private_runtime(paths, true)?;
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
pub async fn execute_init(
    paths: &RootPaths,
    config: &AppConfig,
    skip_creds: bool,
    force_creds: bool,
    no_login_verify: bool,
    browser_mode: &str,
    skill_dir: Option<&str>,
    username: Option<&str>,
    password_stdin: bool,
    install_from_self: bool,
) -> Result<Value, AppError> {
    let interactive = is_interactive_tty();
    let (_, existing_cred) = load_credentials(paths, None);
    let already_has_creds = matches!(existing_cred, CredentialStatus::Configured { .. });

    // Non-interactive fast-fail rule: if uninitialized and caller provided neither `--password-stdin` nor `--skip`,
    // never block waiting for input — fail immediately with exit code 2!
    if !interactive && !skip_creds && !password_stdin && (!already_has_creds || force_creds) {
        return Err(AppError::AuthRequired {
            kind: "init_required",
            reason: "non_interactive_uninitialized".to_string(),
            message: "非交互环境未提供凭据输入流且当前尚未完成凭据初始化，已按规则立即快速失败。".to_string(),
            hint: Some(
                "请在交互终端执行 `scu-litget init`，或通过管道执行 `... | scu-litget init --username <学工号> --password-stdin`。"
                    .to_string(),
            ),
            retry_after_sec: None,
        });
    }

    paths.ensure_base_dirs()?;
    if !paths.config_path().is_file() {
        config.save(paths)?;
    }

    let self_install_res = if install_from_self {
        Some(install_binary_and_path(paths, None, true)?)
    } else {
        None
    };

    let skill_res = install_managed_skill(paths, skill_dir)?;
    let runtime_res = if browser_mode == "none" {
        json!({"status": "skipped_for_offline_check"})
    } else {
        provision_private_runtime(paths, browser_mode == "install")?
    };

    let cred_result = if skip_creds {
        if already_has_creds {
            save_onboarding(paths, "completed");
            json!({
                "status": "already_configured",
                "credentials": existing_cred.to_json(),
            })
        } else {
            save_onboarding(paths, "skipped");
            json!({ "status": "skipped" })
        }
    } else if password_stdin {
        let u = username
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| AppError::input("使用 `--password-stdin` 初始化时必须同时提供 `--username <学工号>`。"))?;
        let pwd = read_password_from_stdin_or_tty(true, "")?;
        save_encrypted_credentials(paths, u, &pwd, None)?;
        save_onboarding(paths, "completed");
        let login_info = if !no_login_verify {
            perform_login(paths, config, None, None, false, Some(false)).await.ok()
        } else {
            None
        };
        json!({
            "status": "completed",
            "username": mask_username(u),
            "login_verified": login_info.is_some(),
        })
    } else if already_has_creds && !force_creds {
        save_onboarding(paths, "completed");
        json!({
            "status": "already_configured",
            "credentials": existing_cred.to_json(),
        })
    } else {
        eprintln!("\n[scu-litget] 引导录入四川大学统一身份认证凭据（独立加密存储，回车可跳过并在下次交互启动时重入）。");
        let def_u = username.unwrap_or("").trim();
        let prompt_u = if def_u.is_empty() {
            "学工号（直接回车跳过）: ".to_string()
        } else {
            format!("学工号 [{def_u}]: ")
        };
        let typed_u = prompt_stderr(&prompt_u)?;
        let final_u = if typed_u.is_empty() {
            def_u.to_string()
        } else {
            typed_u
        };
        if final_u.is_empty() {
            save_onboarding(paths, "skipped");
            json!({ "status": "skipped" })
        } else {
            let pwd = read_password_from_stdin_or_tty(false, "密码: ")?;
            save_encrypted_credentials(paths, &final_u, &pwd, None)?;
            save_onboarding(paths, "completed");
            let login_ok = if !no_login_verify {
                match perform_login(paths, config, None, None, true, Some(false)).await {
                    Ok(_) => true,
                    Err(e) => {
                        eprintln!("[scu-litget] 凭据已加密保存，但即时在线验证未通过：{:?}", e);
                        false
                    }
                }
            } else {
                false
            };
            json!({
                "status": "completed",
                "username": mask_username(&final_u),
                "login_verified": login_ok,
            })
        }
    };

    Ok(make_ok(
        json!({
            "root_dir": paths.root.display().to_string(),
            "binary_install": self_install_res,
            "skill": skill_res,
            "runtime": runtime_res,
            "onboarding": cred_result,
        }),
        None,
    ))
}

// --------------------------------------------------------------------------- Doctor / Upgrade / Uninstall

pub async fn execute_doctor(paths: &RootPaths, config: &AppConfig) -> Result<Value, AppError> {
    let prereq = detect_host_prerequisites();
    let browser = check_or_install_browser_sync(paths, false).unwrap_or_else(|_| {
        json!({"installed": false, "cache_dir": paths.browser_dir().display().to_string()})
    });
    let auth = get_auth_status(paths, config, false).await;
    let cache_summary = cache::enforce_quota(paths, config.cache.max_mb);
    let manifest = load_manifest(paths);
    let onboarding = read_onboarding(paths);

    let healthy = prereq.ready
        && browser.get("installed").and_then(Value::as_bool) == Some(true)
        && paths.manifest_path().is_file();

    Ok(make_ok(
        json!({
            "healthy": healthy,
            "version": env!("CARGO_PKG_VERSION"),
            "root_dir": paths.root.display().to_string(),
            "host_prerequisites": prereq,
            "private_runtime": {
                "venv_exists": paths.venv_python_path().is_file(),
                "worker_exists": paths.worker_script_path().is_file(),
                "browser": browser,
            },
            "auth": auth,
            "onboarding": onboarding,
            "cache": cache_summary,
            "manifest": manifest,
        }),
        None,
    ))
}

fn current_release_asset_name() -> Result<&'static str, AppError> {
    if cfg!(all(target_os = "windows", target_arch = "x86_64")) {
        Ok("scu-litget-x86_64-pc-windows-msvc.exe")
    } else if cfg!(all(target_os = "linux", target_arch = "x86_64")) {
        Ok("scu-litget-x86_64-unknown-linux-gnu")
    } else if cfg!(all(target_os = "linux", target_arch = "aarch64")) {
        Ok("scu-litget-aarch64-unknown-linux-gnu")
    } else {
        Err(AppError::Environment {
            kind: "environment_unavailable",
            message: format!(
                "当前平台 ({}/{}) 暂无预编译 Release 资产，请使用 `--local` 从源码更新。",
                env::consts::OS,
                env::consts::ARCH
            ),
            hint: None,
            details: None,
        })
    }
}

/// Extract release tag (e.g. `v1.0.1`) from GitHub web `302 Location` header
/// (`https://github.com/<owner>/<repo>/releases/tag/v1.0.1` or relative `/.../releases/tag/v1.0.1`).
pub fn extract_release_tag_from_location(location: &str) -> Option<String> {
    let clean = location
        .split(&['?', '#'][..])
        .next()
        .unwrap_or("")
        .trim()
        .trim_end_matches('/');
    let marker = "/releases/tag/";
    let idx = clean.rfind(marker)?;
    let tag = clean[idx + marker.len()..].trim();
    if tag.is_empty() || tag.contains('/') {
        None
    } else {
        Some(tag.to_string())
    }
}

async fn fetch_remote_release_binary(
    paths: &RootPaths,
    force: bool,
) -> Result<(Option<PathBuf>, String, bool), AppError> {
    let asset_name = current_release_asset_name()?;
    let probe_client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(std::time::Duration::from_secs(20))
        .user_agent(crate::models::default_browser_ua())
        .build()
        .map_err(|e| AppError::service(format!("初始化更新探测客户端失败：{e}")))?;

    // Probe GitHub web `/releases/latest` 302 Location header directly (immune to 60/hr unauthenticated API rate limit!)
    let latest_web_url = "https://github.com/refined-fish/scu-litget/releases/latest";
    let resp = probe_client
        .get(latest_web_url)
        .send()
        .await
        .map_err(|e| AppError::service(format!("连接 GitHub Releases 页面失败：{e}")))?;

    let status = resp.status().as_u16();
    if status == 404 {
        return Err(AppError::Service {
            message: "远端 GitHub 仓库尚未发布任何 Release 版本包。".to_string(),
            hint: Some("本地源码仓库可使用 `scu-litget upgrade --local .` 更新。".to_string()),
            diag: None,
        });
    }

    let loc_hdr = resp
        .headers()
        .get(reqwest::header::LOCATION)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let Some(tag) = extract_release_tag_from_location(loc_hdr) else {
        return Err(AppError::Service {
            message: format!(
                "未能从 GitHub Releases 重定向响应解析最新版本号（HTTP {status}）。"
            ),
            hint: Some("若仓库尚未发布 Release，可使用 `scu-litget upgrade --local .` 从本地源码更新。".to_string()),
            diag: None,
        });
    };

    let remote_ver = tag.trim_start_matches('v').to_string();
    let local_ver = env!("CARGO_PKG_VERSION");

    if remote_ver.is_empty() || (!force && remote_ver == local_ver) {
        return Ok((None, local_ver.to_string(), false));
    }

    let bin_url =
        format!("https://github.com/refined-fish/scu-litget/releases/download/{tag}/{asset_name}");
    let sums_url =
        format!("https://github.com/refined-fish/scu-litget/releases/download/{tag}/SHA256SUMS.txt");

    eprintln!(
        "[scu-litget] 正在从 GitHub Release ({tag}) 下载预编译单二进制（当前版本 {local_ver}）..."
    );
    let dl_client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(180))
        .user_agent(crate::models::default_browser_ua())
        .build()
        .map_err(|e| AppError::service(format!("创建下载客户端失败：{e}")))?;

    let bin_bytes = dl_client
        .get(&bin_url)
        .send()
        .await
        .map_err(|e| AppError::service(format!("下载新版本二进制失败：{e}")))?
        .error_for_status()
        .map_err(|e| AppError::service(format!("下载新版本二进制返回错误：{e}")))?
        .bytes()
        .await
        .map_err(|e| AppError::service(format!("读取新版本二进制字节流失败：{e}")))?;

    if let Ok(s_resp) = dl_client.get(&sums_url).send().await {
        if s_resp.status().is_success() {
            if let Ok(sums_txt) = s_resp.text().await {
                let actual_sha = sha256_bytes(&bin_bytes);
                for line in sums_txt.lines() {
                    let parts: Vec<&str> = line.split_whitespace().collect();
                    if parts.len() >= 2 && parts[1].trim_start_matches('*') == asset_name {
                        let expected_sha = parts[0].to_lowercase();
                        if actual_sha != expected_sha {
                            return Err(AppError::service(format!(
                                "新版本二进制 SHA256 校验不匹配（期望 {expected_sha}，实际 {actual_sha}），已中止更新。"
                            )));
                        }
                        break;
                    }
                }
            }
        }
    }

    secure_dir(&paths.bin_dir())?;
    let tmp_bin = paths.bin_dir().join(format!("scu-litget.upgrade.{}", std::process::id()));
    write_atomic(&tmp_bin, &bin_bytes)?;
    Ok((Some(tmp_bin), remote_ver, true))
}

pub async fn execute_upgrade(
    paths: &RootPaths,
    local_repo: Option<&str>,
    force: bool,
    browser_mode: &str,
) -> Result<Value, AppError> {
    // Enforce 3.1 rule: if another `scu-litget` instance is currently running, prompt to wait until it finishes!
    let exclusive = paths.try_acquire_exclusive_upgrade_lock()?;

    let mut binary_updated_from: Option<String> = None;
    let mut target_version = env!("CARGO_PKG_VERSION").to_string();
    let mut sync_via_new_binary = false;

    if let Some(repo_dir_raw) = local_repo {
        let repo_dir = if repo_dir_raw.trim().is_empty() {
            env::current_dir()
                .map_err(|e| AppError::input(format!("无法获取当前工作目录：{e}")))?
        } else {
            expand_tilde(repo_dir_raw)
        };
        let cargo_toml = repo_dir.join("Cargo.toml");
        if !cargo_toml.is_file() {
            return Err(AppError::input(format!(
                "指定本地目录 {} 未找到 Cargo.toml。",
                repo_dir.display()
            )));
        }
        eprintln!("[scu-litget] 正在从本地源码增量构建最新主控二进制...");
        let st = Command::new("cargo")
            .args(["build", "--release"])
            .current_dir(&repo_dir)
            .stdout(Stdio::null())
            .stderr(Stdio::inherit())
            .status()
            .map_err(|e| AppError::service(format!("调用 cargo 构建失败：{e}")))?;
        if !st.success() {
            return Err(AppError::service("本地源码 release 构建未通过。"));
        }
        let bin_name = if cfg!(windows) {
            "scu-litget.exe"
        } else {
            "scu-litget"
        };
        let built = repo_dir.join("target").join("release").join(bin_name);
        install_binary_and_path(paths, Some(&built), false)?;
        binary_updated_from = Some(built.display().to_string());
        sync_via_new_binary = true;
    } else {
        let (dl_opt, remote_ver, updated) = fetch_remote_release_binary(paths, force).await?;
        target_version = remote_ver.clone();
        if let Some(tmp_dl) = dl_opt {
            let res = install_binary_and_path(paths, Some(&tmp_dl), false);
            let _ = fs::remove_file(&tmp_dl);
            res?;
            binary_updated_from = Some(format!("github_release:v{remote_ver}"));
            sync_via_new_binary = updated;
        }
    }

    if sync_via_new_binary {
        // Hand off component sync (`worker` + `SKILL.md` + `manifest.json`) to the newly installed binary!
        drop(exclusive);
        let new_exe = paths.main_binary_path();
        let out = Command::new(&new_exe)
            .args(["init", "--skip", "--browser", browser_mode, "--compact"])
            .stdin(Stdio::null())
            .output()
            .map_err(|e| AppError::service(format!("调用新版主程序完成组件同步失败：{e}")))?;
        if !out.status.success() {
            return Err(AppError::service("新版主程序已替换，但组件增量同步返回非零状态，请运行 `scu-litget init --skip` 检查。"));
        }
        let manifest = load_manifest(paths);
        return Ok(make_ok(
            json!({
                "upgraded": true,
                "binary_updated": true,
                "version": target_version,
                "binary_source": binary_updated_from,
                "components": manifest.components,
            }),
            None,
        ));
    }

    let skill_res = install_managed_skill(paths, None)?;
    let runtime_res = if browser_mode == "skip" {
        provision_private_runtime(paths, false)?
    } else {
        provision_private_runtime(paths, true)?
    };

    let mut manifest = load_manifest(paths);
    save_manifest(paths, &mut manifest)?;

    Ok(make_ok(
        json!({
            "upgraded": true,
            "binary_updated": binary_updated_from.is_some(),
            "version": target_version,
            "binary_source": binary_updated_from,
            "skill": skill_res,
            "runtime": runtime_res,
            "components": manifest.components,
        }),
        None,
    ))
}

fn terminate_managed_processes(paths: &RootPaths) -> usize {
    let runtime_prefix = paths.runtime_dir().display().to_string().to_lowercase();
    if runtime_prefix.len() < 5 {
        return 0;
    }

    #[cfg(windows)]
    {
        let ps = format!(
            r#"$pfx = '{}'; $killed = 0; Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | ForEach-Object {{ $ep = $_.ExecutablePath; if ($ep -and $ep.ToLower().StartsWith($pfx)) {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $killed++ }} }}; Write-Output $killed"#,
            runtime_prefix.replace('\'', "''")
        );
        if let Ok(out) = Command::new("powershell")
            .args(["-NoProfile", "-NonInteractive", "-Command", &ps])
            .output()
        {
            return String::from_utf8_lossy(&out.stdout)
                .trim()
                .parse::<usize>()
                .unwrap_or(0);
        }
        0
    }

    #[cfg(unix)]
    {
        let mut killed = 0usize;
        let my_pid = std::process::id();
        if let Ok(rd) = fs::read_dir("/proc") {
            for entry in rd.flatten() {
                let Ok(pid) = entry.file_name().to_string_lossy().parse::<u32>() else {
                    continue;
                };
                if pid == my_pid {
                    continue;
                }
                if let Ok(exe) = fs::read_link(entry.path().join("exe")) {
                    if exe.to_string_lossy().to_lowercase().starts_with(&runtime_prefix) {
                        let _ = Command::new("kill")
                            .args(["-9", &pid.to_string()])
                            .stdout(Stdio::null())
                            .stderr(Stdio::null())
                            .status();
                        killed += 1;
                    }
                }
            }
        }
        killed
    }
}

pub fn execute_uninstall(paths: &RootPaths) -> Result<Value, AppError> {
    let terminated_count = terminate_managed_processes(paths);
    let manifest = load_manifest(paths);

    // 1. Roll back all external files recorded in manifest.json (Skill + entry shims)
    let mut removed_external = Vec::new();
    for item in &manifest.external_files {
        let p = PathBuf::from(&item.path);
        if p.exists() || p.is_symlink() {
            if fs::remove_file(&p).is_ok() {
                removed_external.push(item.path.clone());
            }
            if item.kind == "skill" {
                if let Some(parent) = p.parent() {
                    let _ = fs::remove_dir(parent);
                }
            }
        }
    }

    // 2. Roll back user-level PATH injections recorded in manifest.json
    rollback_path_injections(&manifest);

    // 3. Delete the entire unified root directory `<ROOT>`
    let root_str = paths.root.display().to_string();
    let self_exe = env::current_exe().ok();
    let running_inside_root = self_exe
        .as_ref()
        .and_then(|e| fs::canonicalize(e).ok())
        .zip(fs::canonicalize(&paths.root).ok())
        .map(|(exe_c, root_c)| exe_c.starts_with(&root_c))
        .unwrap_or(false);

    // Scrub secrets before removal
    crate::config::delete_credentials(paths);

    if !running_inside_root {
        if paths.root.exists() {
            let _ = fs::remove_dir_all(&paths.root);
        }
    } else {
        // Delete all subdirectories except currently locked binary on Windows, then spawn detached final sweep
        for sub in [
            paths.state_dir(),
            paths.cache_dir(),
            paths.runtime_dir(),
        ] {
            if sub.is_dir() {
                let _ = fs::remove_dir_all(&sub);
            }
        }
        let _ = fs::remove_file(paths.config_path());
        let _ = fs::remove_file(paths.manifest_path());

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x08000000;
            let cmd_line = format!(
                "ping 127.0.0.1 -n 2 > nul & rmdir /s /q \"{}\"",
                paths.root.display()
            );
            let _ = Command::new("cmd")
                .args(["/C", &cmd_line])
                .creation_flags(CREATE_NO_WINDOW)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn();
        }
        #[cfg(not(windows))]
        {
            let _ = fs::remove_dir_all(&paths.root);
        }
    }

    Ok(make_ok(
        json!({
            "uninstalled": true,
            "terminated_managed_processes": terminated_count,
            "removed_external_files": removed_external,
            "removed_root_dir": root_str,
        }),
        None,
    ))
}
