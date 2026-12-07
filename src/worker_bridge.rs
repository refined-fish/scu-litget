use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;
use tokio::io::AsyncWriteExt;
use tokio::process::Command as TokioCommand;

use crate::auth::is_interactive_tty;
use crate::models::{AppError, FetchDiag, ENGINE_BROWSER_ID};
use crate::paths::{secure_dir, write_atomic, RootPaths};

pub const EMBEDDED_WORKER_PY: &str = include_str!("../worker/scu_worker.py");
pub const LOCKED_CLOAKBROWSER_VER: &str = "0.6.5";
pub const LOCKED_PLAYWRIGHT_VER: &str = "1.62.0";

pub const WORKER_REQUIRED_PACKAGES: &[&str] = &[
    "playwright==1.62.0",
    "cloakbrowser==0.6.5",
    "pymupdf>=1.24.0",
    "pymupdf4llm>=0.0.17",
    "beautifulsoup4>=4.12.0",
    "lxml>=5.0.0",
    "ddddocr==1.6.1",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HostPrereqReport {
    pub ready: bool,
    pub host_python: Option<String>,
    pub host_python_version: Option<String>,
    pub host_uv: Option<String>,
    pub has_gui: bool,
    pub missing_os_deps: Vec<String>,
    pub manual_install_hints: Vec<String>,
}

pub fn embedded_worker_sha256() -> String {
    let mut h = Sha256::new();
    h.update(EMBEDDED_WORKER_PY.as_bytes());
    hex::encode(h.finalize())
}

pub fn has_desktop_gui() -> bool {
    if let Ok(v) = env::var("SCU_LITGET_GUI") {
        let low = v.trim().to_lowercase();
        if matches!(low.as_str(), "1" | "true" | "yes") {
            return true;
        }
        if matches!(low.as_str(), "0" | "false" | "no") {
            return false;
        }
    }
    if cfg!(target_os = "windows") {
        env::var("SESSIONNAME")
            .map(|s| !s.eq_ignore_ascii_case("services"))
            .unwrap_or(true)
    } else {
        env::var("DISPLAY")
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false)
            || env::var("WAYLAND_DISPLAY")
                .map(|s| !s.trim().is_empty())
                .unwrap_or(false)
    }
}

fn check_python_candidate(bin: &Path, extra_args: &[&str]) -> Option<(PathBuf, String)> {
    let out = Command::new(bin)
        .args(extra_args)
        .args([
            "-c",
            "import sys, venv; v=sys.version_info; print(f'{sys.base_prefix}|' + str(sys.executable) + f'|{v.major}.{v.minor}.{v.micro}')",
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let line = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let parts: Vec<&str> = line.split('|').collect();
    if parts.len() != 3 {
        return None;
    }
    let base_prefix = PathBuf::from(parts[0]);
    let exe_path = PathBuf::from(parts[1]);
    let ver = parts[2].to_string();
    let ver_nums: Vec<u32> = ver.split('.').filter_map(|x| x.parse().ok()).collect();
    if ver_nums.len() < 2 {
        return None;
    }
    let (maj, min) = (ver_nums[0], ver_nums[1]);
    if maj != 3 || !(11..=13).contains(&min) {
        return None;
    }
    // Prefer base interpreter path if available so we never chain onto a transient project `.venv`
    let base_exe = if cfg!(target_os = "windows") {
        base_prefix.join("python.exe")
    } else {
        base_prefix.join("bin").join(format!("python{maj}.{min}"))
    };
    if base_exe.is_file() {
        Some((base_exe, ver))
    } else if exe_path.is_file() {
        Some((exe_path, ver))
    } else {
        None
    }
}

fn find_command_in_path(name: &str) -> Option<PathBuf> {
    let checker = if cfg!(target_os = "windows") {
        "where.exe"
    } else {
        "which"
    };
    let out = Command::new(checker)
        .arg(name)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    String::from_utf8_lossy(&out.stdout)
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty() && !l.to_lowercase().contains("windowsapps\\python"))
        .map(PathBuf::from)
        .find(|p| p.is_file())
}

pub fn discover_host_python_and_uv() -> (Option<(PathBuf, String)>, Option<PathBuf>) {
    let uv_bin = find_command_in_path("uv");

    // 1. Ask host `uv` for an already-installed compatible Python (never auto-downloading)
    if let Some(uv) = &uv_bin {
        if let Ok(out) = Command::new(uv)
            .args([
                "python",
                "find",
                "--no-project",
                "--no-python-downloads",
                ">=3.11,<=3.13",
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output()
        {
            if out.status.success() {
                let p = PathBuf::from(String::from_utf8_lossy(&out.stdout).trim());
                if p.is_file() {
                    if let Some(found) = check_python_candidate(&p, &[]) {
                        return (Some(found), uv_bin);
                    }
                }
            }
        }
    }

    // 2. Windows `py` launcher (`-3.12`, `-3.13`, `-3.11`)
    if cfg!(target_os = "windows") {
        if let Some(py_launcher) = find_command_in_path("py") {
            for flag in ["-3.12", "-3.13", "-3.11"] {
                if let Some(found) = check_python_candidate(&py_launcher, &[flag]) {
                    return (Some(found), uv_bin);
                }
            }
        }
    }

    // 3. Standard PATH python binaries
    for name in ["python3.12", "python3.13", "python3.11", "python3", "python"] {
        if let Some(p) = find_command_in_path(name) {
            if let Some(found) = check_python_candidate(&p, &[]) {
                return (Some(found), uv_bin);
            }
        }
    }

    (None, uv_bin)
}

fn check_os_shared_libs() -> (Vec<String>, Vec<String>) {
    let mut missing = Vec::new();
    let mut hints = Vec::new();

    if cfg!(target_os = "windows") {
        let sys_root = env::var("SystemRoot").unwrap_or_else(|_| r"C:\Windows".to_string());
        let vc_dll = PathBuf::from(sys_root).join("System32").join("vcruntime140.dll");
        if !vc_dll.is_file() {
            missing.push("vcruntime140.dll (MSVC Redistributable x64)".to_string());
            hints.push(
                "请手动安装 Windows VC++ 运行库：winget install Microsoft.VCRedist.2015+.x64"
                    .to_string(),
            );
        }
        return (missing, hints);
    }

    #[cfg(target_os = "linux")]
    {
        let ld_cache = Command::new("ldconfig")
            .arg("-p")
            .output()
            .ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).to_string())
            .unwrap_or_default();
        let required_libs = [
            ("libnss3.so", "libnss3"),
            ("libatk-1.0.so.0", "libatk1.0-0"),
            ("libgbm.so.1", "libgbm1"),
            ("libasound.so.2", "libasound2 / libasound2t64"),
            ("libxkbcommon.so.0", "libxkbcommon0"),
        ];
        if !ld_cache.is_empty() {
            for (so_name, pkg_name) in required_libs {
                if !ld_cache.contains(so_name) {
                    missing.push(format!("{so_name} ({pkg_name})"));
                }
            }
        }
        let has_fonts = Path::new("/usr/share/fonts").is_dir()
            && fs::read_dir("/usr/share/fonts")
                .map(|mut d| d.next().is_some())
                .unwrap_or(false);
        if !has_fonts {
            missing.push("system-fonts (fonts-noto-cjk / fonts-liberation)".to_string());
        }
        if !missing.is_empty() {
            hints.push(
                "Ubuntu/Debian 请手动安装缺失系统组件：sudo apt update && sudo apt install -y libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2 fonts-liberation fonts-noto-cjk".to_string(),
            );
        }
    }

    (missing, hints)
}

pub fn detect_host_prerequisites() -> HostPrereqReport {
    let (py_opt, uv_opt) = discover_host_python_and_uv();
    let (missing_os, mut hints) = check_os_shared_libs();

    if py_opt.is_none() {
        if uv_opt.is_some() {
            hints.push(
                "检测到宿主已安装 `uv`，但尚未安装兼容版本的 Python 解释器（需 3.11~3.13）；请手动执行：uv python install 3.12".to_string(),
            );
        } else if cfg!(target_os = "windows") {
            hints.push(
                "未检测到宿主 Python 3.11~3.13 环境；请手动执行 `winget install Python.Python.3.12`（或先安装 uv 后执行 `uv python install 3.12`）。".to_string(),
            );
        } else {
            hints.push(
                "未检测到宿主 Python 3.11~3.13（含 venv 模块）；请通过系统包管理器手动安装（如 `sudo apt install -y python3 python3-venv`）或使用 `uv python install 3.12`。".to_string(),
            );
        }
    }

    HostPrereqReport {
        ready: py_opt.is_some() && missing_os.is_empty(),
        host_python: py_opt.as_ref().map(|(p, _)| p.display().to_string()),
        host_python_version: py_opt.as_ref().map(|(_, v)| v.clone()),
        host_uv: uv_opt.map(|p| p.display().to_string()),
        has_gui: has_desktop_gui(),
        missing_os_deps: missing_os,
        manual_install_hints: hints,
    }
}

pub fn sync_embedded_worker(paths: &RootPaths) -> Result<PathBuf, AppError> {
    secure_dir(&paths.worker_dir())?;
    let script_path = paths.worker_script_path();
    let expected_hash = embedded_worker_sha256();
    let hash_file = paths.worker_dir().join("worker.sha256");

    let needs_write = !script_path.is_file()
        || fs::read_to_string(&hash_file)
            .map(|h| h.trim() != expected_hash)
            .unwrap_or(true);

    if needs_write {
        write_atomic(&script_path, EMBEDDED_WORKER_PY.as_bytes())?;
        write_atomic(&hash_file, expected_hash.as_bytes())?;
    }
    Ok(script_path)
}

fn venv_packages_healthy(venv_py: &Path) -> bool {
    if !venv_py.is_file() {
        return false;
    }
    Command::new(venv_py)
        .args([
            "-c",
            "import playwright, cloakbrowser, pymupdf, pymupdf4llm, bs4, lxml, ddddocr",
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

/// Provision `<ROOT>/runtime/venv`, `<ROOT>/runtime/worker`, and optionally `<ROOT>/runtime/browser`
/// using the host's Python interpreter (and host `uv` if present), leaving ZERO external package cache behind.
pub fn provision_private_runtime(
    paths: &RootPaths,
    install_browser: bool,
) -> Result<Value, AppError> {
    let prereq = detect_host_prerequisites();
    if !prereq.ready {
        return Err(AppError::Environment {
            kind: "environment_unavailable",
            message: "宿主前置环境缺失或版本不兼容，请按提示手动安装后重试。".to_string(),
            hint: prereq.manual_install_hints.first().cloned(),
            details: Some(serde_json::to_value(&prereq).unwrap_or_else(|_| json!({}))),
        });
    }

    let host_py = PathBuf::from(prereq.host_python.as_ref().unwrap());
    secure_dir(&paths.runtime_dir())?;
    let worker_script = sync_embedded_worker(paths)?;
    let venv_py = paths.venv_python_path();

    let mut venv_rebuilt = false;
    if !venv_packages_healthy(&venv_py) {
        venv_rebuilt = true;
        eprintln!("[scu-litget] 正在内部根目录构建隔离 Python 虚拟环境并拉取专属依赖（零全局缓存）...");
        let tmp_pkg_cache = paths.runtime_dir().join(".tmp-pkg-cache");
        let _ = fs::create_dir_all(&tmp_pkg_cache);

        let install_ok = if let Some(uv_str) = &prereq.host_uv {
            let uv_bin = PathBuf::from(uv_str);
            let r1 = Command::new(&uv_bin)
                .arg("venv")
                .arg("--python")
                .arg(&host_py)
                .arg("--clear")
                .arg(paths.venv_dir())
                .env("UV_CACHE_DIR", &tmp_pkg_cache)
                .env("UV_NO_CACHE", "1")
                .output();
            match r1 {
                Ok(o1) if o1.status.success() => {
                    let r2 = Command::new(&uv_bin)
                        .arg("pip")
                        .arg("install")
                        .arg("--python")
                        .arg(&venv_py)
                        .arg("--no-cache")
                        .args(WORKER_REQUIRED_PACKAGES)
                        .env("UV_CACHE_DIR", &tmp_pkg_cache)
                        .env("UV_NO_CACHE", "1")
                        .output();
                    if let Ok(o2) = &r2 {
                        let msg = String::from_utf8_lossy(&o2.stderr);
                        if !msg.trim().is_empty() {
                            eprintln!("{msg}");
                        }
                    }
                    r2.map(|o| o.status.success()).unwrap_or(false)
                }
                Ok(o1) => {
                    eprintln!("{}", String::from_utf8_lossy(&o1.stderr));
                    false
                }
                Err(_) => false,
            }
        } else {
            let r1 = Command::new(&host_py)
                .arg("-m")
                .arg("venv")
                .arg("--clear")
                .arg(paths.venv_dir())
                .output();
            match r1 {
                Ok(o1) if o1.status.success() => {
                    let r2 = Command::new(&venv_py)
                        .args([
                            "-m",
                            "pip",
                            "install",
                            "--no-cache-dir",
                            "--disable-pip-version-check",
                        ])
                        .args(WORKER_REQUIRED_PACKAGES)
                        .env("PIP_CACHE_DIR", &tmp_pkg_cache)
                        .output();
                    if let Ok(o2) = &r2 {
                        let msg = String::from_utf8_lossy(&o2.stderr);
                        if !msg.trim().is_empty() {
                            eprintln!("{msg}");
                        }
                    }
                    r2.map(|o| o.status.success()).unwrap_or(false)
                }
                Ok(o1) => {
                    eprintln!("{}", String::from_utf8_lossy(&o1.stderr));
                    false
                }
                Err(_) => false,
            }
        };

        let _ = fs::remove_dir_all(&tmp_pkg_cache);
        if !install_ok || !venv_packages_healthy(&venv_py) {
            return Err(AppError::Environment {
                kind: "environment_unavailable",
                message: "构建内部私有 Python 依赖环境未成功，请检查网络连接或前置环境。".to_string(),
                hint: Some("可重新运行 `scu-litget init` 重试。".to_string()),
                details: None,
            });
        }
    }

    let browser_res = check_or_install_browser_sync(paths, install_browser)?;
    Ok(json!({
        "venv_dir": paths.venv_dir().display().to_string(),
        "venv_rebuilt": venv_rebuilt,
        "worker_script": worker_script.display().to_string(),
        "worker_sha256": embedded_worker_sha256(),
        "browser": browser_res,
    }))
}

pub fn check_or_install_browser_sync(
    paths: &RootPaths,
    install: bool,
) -> Result<Value, AppError> {
    let venv_py = paths.venv_python_path();
    if !venv_py.is_file() {
        return Ok(json!({
            "installed": false,
            "browser": ENGINE_BROWSER_ID,
            "cache_dir": paths.browser_dir().display().to_string(),
        }));
    }
    let worker_script = sync_embedded_worker(paths)?;
    let req = serde_json::to_vec(&json!({
        "action": "check_browser",
        "browser_dir": paths.browser_dir().display().to_string(),
        "install": install,
    }))
    .unwrap();

    let mut child = Command::new(&venv_py)
        .arg(&worker_script)
        .env("PYTHONIOENCODING", "utf-8")
        .env("CLOAKBROWSER_CACHE_DIR", paths.browser_dir())
        .env("CLOAKBROWSER_AUTO_UPDATE", "false")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .map_err(|e| AppError::service(format!("启动内部检查进程失败：{e}")))?;

    if let Some(mut sin) = child.stdin.take() {
        use std::io::Write;
        let _ = sin.write_all(&req);
    }
    let out = child
        .wait_with_output()
        .map_err(|e| AppError::service(format!("等待浏览器内核检查失败：{e}")))?;
    let line = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let v: Value = serde_json::from_str(&line).unwrap_or_else(|_| json!({"ok": false}));
    if install && v.get("installed").and_then(Value::as_bool) != Some(true) {
        return Err(AppError::Environment {
            kind: "environment_unavailable",
            message: "下载或校验专用浏览器内核未成功。".to_string(),
            hint: Some("请检查网络连接后重新执行 `scu-litget init`。".to_string()),
            details: Some(v),
        });
    }
    Ok(v)
}

pub fn is_runtime_ready(paths: &RootPaths) -> bool {
    let venv_py = paths.venv_python_path();
    if !venv_py.is_file() {
        return false;
    }
    let bdir = paths.browser_dir();
    bdir.is_dir()
        && fs::read_dir(&bdir)
            .map(|mut d| d.next().is_some())
            .unwrap_or(false)
}

pub async fn invoke_worker(
    paths: &RootPaths,
    mut payload: Value,
    timeout: Duration,
) -> Result<Value, AppError> {
    let venv_py = paths.venv_python_path();
    if !venv_py.is_file() {
        if is_interactive_tty() {
            provision_private_runtime(paths, true)?;
        } else {
            return Err(AppError::AuthRequired {
                kind: "init_required",
                reason: "runtime_uninitialized".to_string(),
                message: "私有运行时依赖尚未初始化，非交互环境已立即快速失败。".to_string(),
                hint: Some("请先在终端执行 `scu-litget init` 完成初始化。".to_string()),
                retry_after_sec: None,
            });
        }
    }
    let worker_script = sync_embedded_worker(paths)?;
    payload["browser_dir"] = json!(paths.browser_dir().display().to_string());
    payload["profile_dir"] = json!(paths.browser_profile_dir().display().to_string());
    payload["storage_state_path"] = json!(paths.storage_state_path().display().to_string());
    payload["carsi_bound_path"] = json!(paths.carsi_bound_path().display().to_string());

    let req_bytes = serde_json::to_vec(&payload)
        .map_err(|e| AppError::service(format!("编码内部任务请求失败：{e}")))?;

    let mut child = TokioCommand::new(&venv_py)
        .arg(&worker_script)
        .env("PYTHONIOENCODING", "utf-8")
        .env("CLOAKBROWSER_CACHE_DIR", paths.browser_dir())
        .env("CLOAKBROWSER_AUTO_UPDATE", "false")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| AppError::Environment {
            kind: "environment_unavailable",
            message: format!("无法启动内部私有工作进程：{e}"),
            hint: Some("请运行 `scu-litget doctor` 或 `scu-litget init` 修复运行环境。".to_string()),
            details: None,
        })?;

    if let Some(mut sin) = child.stdin.take() {
        let _ = sin.write_all(&req_bytes).await;
        let _ = sin.shutdown().await;
    }

    let out = tokio::time::timeout(timeout, child.wait_with_output())
        .await
        .map_err(|_| AppError::Service {
            message: format!("抓取工作进程执行超时（>{} 秒），已终止受管子进程。", timeout.as_secs()),
            hint: Some("可在 config.json 中调大 browser.timeout_sec 后重试。".to_string()),
            diag: Some(FetchDiag {
                url: payload
                    .get("target_url")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
                stage: "worker_timeout".to_string(),
                challenge_type: None,
                http_status: None,
                scu_channel: payload
                    .get("scu_channel")
                    .and_then(Value::as_str)
                    .map(ToString::to_string),
                browser: ENGINE_BROWSER_ID.to_string(),
            }),
        })?
        .map_err(|e| AppError::service(format!("读取内部工作进程响应失败：{e}")))?;

    let last_line = String::from_utf8_lossy(&out.stdout)
        .lines()
        .rfind(|l| !l.trim().is_empty())
        .unwrap_or("")
        .to_string();
    let resp: Value = serde_json::from_str(&last_line).map_err(|_| AppError::Service {
        message: format!(
            "内部工作进程异常退出（退出码 {:?}），未返回有效结构化数据。",
            out.status.code()
        ),
        hint: Some("请运行 `scu-litget doctor` 检查浏览器内核与系统依赖库状态。".to_string()),
        diag: Some(FetchDiag::default()),
    })?;

    if resp.get("ok").and_then(Value::as_bool) == Some(true) {
        return Ok(resp);
    }

    let err_kind = resp
        .get("error_kind")
        .and_then(Value::as_str)
        .unwrap_or("service");
    let msg = resp
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("机构通道页面处理未成功。")
        .to_string();
    let err_reason = resp
        .get("reason")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let response_channel = resp
        .get("scu_channel")
        .and_then(Value::as_str)
        .map(ToString::to_string);
    let diag = FetchDiag {
        url: resp
            .get("url")
            .and_then(Value::as_str)
            .or_else(|| payload.get("target_url").and_then(Value::as_str))
            .unwrap_or("")
            .to_string(),
        stage: resp
            .get("stage")
            .and_then(Value::as_str)
            .unwrap_or("fetch")
            .to_string(),
        challenge_type: resp
            .get("challenge_type")
            .and_then(Value::as_str)
            .map(ToString::to_string),
        http_status: resp
            .get("http_status")
            .and_then(Value::as_u64)
            .map(|n| n as u16),
        scu_channel: response_channel.or_else(|| {
            payload
                .get("scu_channel")
                .and_then(Value::as_str)
                .map(ToString::to_string)
        }),
        browser: resp
            .get("browser")
            .and_then(Value::as_str)
            .unwrap_or(ENGINE_BROWSER_ID)
            .to_string(),
    };

    match err_kind {
        "scu_auth_required" => Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: resp
                .get("reason")
                .and_then(Value::as_str)
                .unwrap_or("session_expired")
                .to_string(),
            message: msg,
            hint: Some(crate::auth::auth_hint_for_reason("session_expired")),
            retry_after_sec: None,
        }),
        "human_verification_required" => {
            let hint = if err_reason == "gui_unavailable" {
                "目标站点要求人工访问验证，但当前运行环境无法拉起可视化窗口，已快速失败；请在具备图形界面的终端运行 `--headed` 后重试。"
            } else {
                "目标站点要求完成访问验证；程序已尝试在可用环境中拉起可视窗口，请在窗口中完成验证后重试。"
            };
            Err(AppError::VerificationRequired {
                message: msg,
                hint: Some(hint.to_string()),
                diag,
            })
        }
        "environment_unavailable" => Err(AppError::Environment {
            kind: "environment_unavailable",
            message: msg,
            hint: Some("请运行 `scu-litget doctor` 查看环境检查详情或执行 `scu-litget init`。".to_string()),
            details: None,
        }),
        _ => {
            let service_hint = if diag.challenge_type.as_deref() == Some("cf_origin_unreachable") {
                "目标站点的 Cloudflare 源站连接失败（WebVPN/CARSI 映射可能不可达），非人工验证可解决；请稍后重试，或运行 `scu-litget open \"<标识符>\" --carsi` 尝试 CARSI 通道。"
            } else if diag.challenge_type.as_deref() == Some("access_blocked") {
                "目标站点返回硬性访问限制页（非可点击验证），可能是出版商 WAF、订阅或通道限制；请稍后重试，或运行 `scu-litget open \"<标识符>\"` / `--carsi` 人工确认通道。"
            } else if diag.scu_channel.as_deref() == Some("carsi") {
                "若首次访问该 CARSI 出版商需机构授权确认，可在桌面终端运行 `scu-litget open \"<标识符>\" --carsi`。"
            } else if diag.http_status == Some(403) {
                "目标站点返回 HTTP 403 访问限制；可在桌面终端附带 `--headed` 运行，或执行 `scu-litget open \"<标识符>\"`（支持 CARSI 的出版商可加 `--carsi`）建立会话后重试。"
            } else {
                "请检查 `error.details` 中的 URL 与阶段信息；桌面环境可执行 `scu-litget open \"<标识符>\"` 排查页面状态。"
            };
            Err(AppError::Service {
                message: msg,
                hint: Some(service_hint.to_string()),
                diag: Some(diag),
            })
        }
    }
}

pub async fn solve_captcha_via_worker(paths: &RootPaths, png_b64: &str) -> Option<String> {
    let venv_py = paths.venv_python_path();
    if !venv_py.is_file() {
        return None;
    }
    let worker_script = sync_embedded_worker(paths).ok()?;
    let req_bytes = serde_json::to_vec(&json!({
        "action": "ocr",
        "png_b64": png_b64,
    }))
    .ok()?;

    let mut child = TokioCommand::new(&venv_py)
        .arg(&worker_script)
        .env("PYTHONIOENCODING", "utf-8")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .ok()?;
    if let Some(mut sin) = child.stdin.take() {
        let _ = sin.write_all(&req_bytes).await;
        let _ = sin.shutdown().await;
    }
    let out = tokio::time::timeout(Duration::from_secs(12), child.wait_with_output())
        .await
        .ok()?
        .ok()?;
    let line = String::from_utf8_lossy(&out.stdout)
        .lines()
        .rfind(|l| !l.trim().is_empty())?
        .to_string();
    let v: Value = serde_json::from_str(&line).ok()?;
    v.get("text")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
}
