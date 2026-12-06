use fs2::FileExt;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::thread;
use std::time::{Duration, Instant};

use crate::models::AppError;

pub const APP_DIR_NAME: &str = "scu-litget";

#[derive(Debug, Clone)]
pub struct RootPaths {
    pub root: PathBuf,
    pub is_custom_override: bool,
}

impl RootPaths {
    /// Resolve the single unified root directory (`~/.scu-litget` on Linux, `%LOCALAPPDATA%\scu-litget` on Windows).
    /// Never uses Windows `Roaming` (`%APPDATA%`). Supports `SCU_LITGET_HOME` override for isolated testing.
    pub fn resolve() -> Result<Self, AppError> {
        if let Ok(custom) = env::var("SCU_LITGET_HOME") {
            let trimmed = custom.trim();
            if !trimmed.is_empty() {
                return Ok(Self {
                    root: expand_tilde(trimmed),
                    is_custom_override: true,
                });
            }
        }

        if cfg!(target_os = "windows") {
            let local_appdata = env::var("LOCALAPPDATA")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .map(PathBuf::from)
                .or_else(|| {
                    env::var("USERPROFILE")
                        .ok()
                        .filter(|s| !s.trim().is_empty())
                        .map(|u| PathBuf::from(u.trim()).join("AppData").join("Local"))
                })
                .ok_or_else(|| {
                    AppError::config("无法定位 Windows LOCALAPPDATA 目录，请检查系统环境变量或设置 SCU_LITGET_HOME。")
                })?;

            // Hard safety check against Roaming directory
            let low = local_appdata.to_string_lossy().to_lowercase();
            if low.contains("\\appdata\\roaming") {
                return Err(AppError::config(
                    "检测到 LOCALAPPDATA 异常指向 Roaming 目录，已按安全原则拒绝写入。",
                ));
            }
            Ok(Self {
                root: local_appdata.join(APP_DIR_NAME),
                is_custom_override: false,
            })
        } else {
            let home = user_home_dir().ok_or_else(|| {
                AppError::config("无法定位用户 HOME 目录，请检查 HOME 环境变量或设置 SCU_LITGET_HOME。")
            })?;
            Ok(Self {
                root: home.join(format!(".{APP_DIR_NAME}")),
                is_custom_override: false,
            })
        }
    }

    pub fn from_root(root: PathBuf) -> Self {
        Self {
            root,
            is_custom_override: true,
        }
    }

    pub fn bin_dir(&self) -> PathBuf {
        self.root.join("bin")
    }

    pub fn main_binary_path(&self) -> PathBuf {
        let name = if cfg!(target_os = "windows") {
            "scu-litget.exe"
        } else {
            "scu-litget"
        };
        self.bin_dir().join(name)
    }

    pub fn config_path(&self) -> PathBuf {
        self.root.join("config.json")
    }

    pub fn credentials_path(&self) -> PathBuf {
        self.root.join("credentials.enc")
    }

    pub fn manifest_path(&self) -> PathBuf {
        self.root.join("manifest.json")
    }

    pub fn state_dir(&self) -> PathBuf {
        self.root.join("state")
    }

    pub fn storage_state_path(&self) -> PathBuf {
        self.state_dir().join("storage_state.json")
    }

    pub fn idaas_token_path(&self) -> PathBuf {
        self.state_dir().join("idaas_token.json")
    }

    pub fn auth_failure_path(&self) -> PathBuf {
        self.state_dir().join("auth_failure.json")
    }

    pub fn onboarding_path(&self) -> PathBuf {
        self.state_dir().join("onboarding.json")
    }

    pub fn acl_cache_path(&self) -> PathBuf {
        self.state_dir().join("acl_cache.json")
    }

    pub fn site_list_path(&self) -> PathBuf {
        self.state_dir().join("site_list.json")
    }

    pub fn carsi_bound_path(&self) -> PathBuf {
        self.state_dir().join("carsi_bound.json")
    }

    pub fn device_id_path(&self) -> PathBuf {
        self.state_dir().join("device_id")
    }

    pub fn session_check_path(&self) -> PathBuf {
        self.state_dir().join("session_check.json")
    }

    pub fn session_lock_path(&self) -> PathBuf {
        self.state_dir().join("session.lock")
    }

    pub fn runtime_lock_path(&self) -> PathBuf {
        self.state_dir().join("runtime.lock")
    }

    pub fn cache_dir(&self) -> PathBuf {
        self.root.join("cache")
    }

    pub fn paper_cache_dir(&self, slug: &str) -> PathBuf {
        self.cache_dir().join(slug)
    }

    pub fn runtime_dir(&self) -> PathBuf {
        self.root.join("runtime")
    }

    pub fn venv_dir(&self) -> PathBuf {
        self.runtime_dir().join("venv")
    }

    pub fn venv_python_path(&self) -> PathBuf {
        if cfg!(target_os = "windows") {
            self.venv_dir().join("Scripts").join("python.exe")
        } else {
            self.venv_dir().join("bin").join("python")
        }
    }

    pub fn worker_dir(&self) -> PathBuf {
        self.runtime_dir().join("worker")
    }

    pub fn worker_script_path(&self) -> PathBuf {
        self.worker_dir().join("scu_worker.py")
    }

    pub fn browser_dir(&self) -> PathBuf {
        self.runtime_dir().join("browser")
    }

    pub fn browser_profile_dir(&self) -> PathBuf {
        self.runtime_dir().join("browser-profile")
    }

    pub fn ensure_base_dirs(&self) -> Result<(), AppError> {
        secure_dir(&self.root)?;
        secure_dir(&self.state_dir())?;
        secure_dir(&self.cache_dir())?;
        Ok(())
    }

    /// Acquire a shared/exclusive runtime activity lock so `upgrade` can detect active commands.
    pub fn acquire_activity_lock(&self) -> Result<FileGuard, AppError> {
        self.ensure_base_dirs()?;
        let f = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .open(self.runtime_lock_path())
            .map_err(|e| AppError::config(format!("无法打开运行锁文件：{e}")))?;
        let _ = f.try_lock_shared();
        Ok(FileGuard { file: f })
    }

    /// Used by `upgrade` to ensure no other `scu-litget` instance is currently running.
    pub fn try_acquire_exclusive_upgrade_lock(&self) -> Result<FileGuard, AppError> {
        self.ensure_base_dirs()?;
        let f = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(self.runtime_lock_path())
            .map_err(|e| AppError::config(format!("无法打开运行锁文件：{e}")))?;
        match f.try_lock_exclusive() {
            Ok(()) => Ok(FileGuard { file: f }),
            Err(_) => Err(AppError::Environment {
                kind: "runtime_busy",
                message: "检测到另一个 scu-litget 实例正在运行，请等待当前任务结束后再执行更新（upgrade）。".to_string(),
                hint: Some("确认所有后台抓取或打开的浏览器窗口已关闭后重试 `scu-litget upgrade`。".to_string()),
                details: None,
            }),
        }
    }

    /// Serialize browser profile & authentication session operations across processes.
    pub fn acquire_session_lock(&self, timeout: Duration) -> Result<FileGuard, AppError> {
        self.ensure_base_dirs()?;
        let f = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(self.session_lock_path())
            .map_err(|e| AppError::config(format!("无法打开会话互斥锁文件：{e}")))?;
        let deadline = Instant::now() + timeout;
        loop {
            if f.try_lock_exclusive().is_ok() {
                return Ok(FileGuard { file: f });
            }
            if Instant::now() >= deadline {
                return Err(AppError::Environment {
                    kind: "browser_busy",
                    message: "持久化会话或浏览器实例正被另一个 scu-litget 进程占用，请等待其结束后串行重试。".to_string(),
                    hint: Some("请串行执行 `text`、`assets`、`pdf`、`open` 等命令，切勿并发调用。".to_string()),
                    details: None,
                });
            }
            thread::sleep(Duration::from_millis(150));
        }
    }
}

pub struct FileGuard {
    file: File,
}

impl Drop for FileGuard {
    fn drop(&mut self) {
        let _ = self.file.unlock();
    }
}

pub fn user_home_dir() -> Option<PathBuf> {
    if cfg!(target_os = "windows") {
        env::var("USERPROFILE")
            .ok()
            .or_else(|| env::var("HOME").ok())
            .filter(|s| !s.trim().is_empty())
            .map(|s| PathBuf::from(s.trim()))
    } else {
        env::var("HOME")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(|s| PathBuf::from(s.trim()))
    }
}

pub fn expand_tilde(raw: &str) -> PathBuf {
    let trimmed = raw.trim();
    if trimmed == "~" {
        if let Some(h) = user_home_dir() {
            return h;
        }
    } else if let Some(rest) = trimmed.strip_prefix("~/").or_else(|| trimmed.strip_prefix("~\\")) {
        if let Some(h) = user_home_dir() {
            return h.join(rest);
        }
    }
    PathBuf::from(trimmed)
}

pub fn secure_dir(path: &Path) -> Result<(), AppError> {
    fs::create_dir_all(path)
        .map_err(|e| AppError::config(format!("无法创建目录 {}：{e}", path.display())))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
    }
    Ok(())
}

/// Enforce current-user-only permissions (`0600` on Linux, isolated DACL via `icacls` on Windows).
pub fn secure_private_file(path: &Path) -> Result<(), AppError> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))
            .map_err(|e| AppError::config(format!("无法设置敏感文件 0600 权限 {}：{e}", path.display())))?;
    }
    #[cfg(windows)]
    {
        let user = env::var("USERNAME").unwrap_or_default().trim().to_string();
        let domain = env::var("USERDOMAIN").unwrap_or_default().trim().to_string();
        if !user.is_empty() {
            let principal = if domain.is_empty() {
                user
            } else {
                format!("{domain}\\{user}")
            };
            let status = Command::new("icacls")
                .arg(path)
                .arg("/inheritance:r")
                .arg("/grant:r")
                .arg(format!("{principal}:F"))
                .stdout( std::process::Stdio::null() )
                .stderr( std::process::Stdio::null() )
                .status();
            if status.map(|s| !s.success()).unwrap_or(true) {
                // Fallback using `whoami` output if domain resolution differs
                if let Ok(who) = Command::new("whoami").output() {
                    let who_str = String::from_utf8_lossy(&who.stdout).trim().to_string();
                    if !who_str.is_empty() {
                        let _ = Command::new("icacls")
                            .arg(path)
                            .arg("/inheritance:r")
                            .arg("/grant:r")
                            .arg(format!("{who_str}:F"))
                            .stdout(std::process::Stdio::null())
                            .stderr(std::process::Stdio::null())
                            .status();
                    }
                }
            }
        }
    }
    Ok(())
}

pub fn write_atomic(path: &Path, bytes: &[u8]) -> Result<(), AppError> {
    if let Some(parent) = path.parent() {
        secure_dir(parent)?;
    }
    let tmp = path.with_extension(format!("tmp.{}", std::process::id()));
    {
        let mut f = File::create(&tmp)
            .map_err(|e| AppError::config(format!("无法写入临时文件 {}：{e}", tmp.display())))?;
        f.write_all(bytes)
            .and_then(|_| f.sync_all())
            .map_err(|e| AppError::config(format!("写入文件 {} 失败：{e}", path.display())))?;
    }
    if cfg!(windows) && path.exists() {
        let _ = fs::remove_file(path);
    }
    fs::rename(&tmp, path).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        AppError::config(format!("原子替换文件 {} 失败：{e}", path.display()))
    })
}

pub fn write_private_atomic(path: &Path, bytes: &[u8]) -> Result<(), AppError> {
    if let Some(parent) = path.parent() {
        secure_dir(parent)?;
    }
    let tmp = path.with_extension(format!("sec.tmp.{}", std::process::id()));
    {
        let mut opts = OpenOptions::new();
        opts.create(true).write(true).truncate(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut f = opts
            .open(&tmp)
            .map_err(|e| AppError::config(format!("无法创建受保护临时文件 {}：{e}", tmp.display())))?;
        f.write_all(bytes)
            .and_then(|_| f.sync_all())
            .map_err(|e| AppError::config(format!("写入受保护文件 {} 失败：{e}", path.display())))?;
    }
    secure_private_file(&tmp)?;
    if cfg!(windows) && path.exists() {
        let _ = fs::remove_file(path);
    }
    fs::rename(&tmp, path).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        AppError::config(format!("原子替换受保护文件 {} 失败：{e}", path.display()))
    })?;
    secure_private_file(path)
}
