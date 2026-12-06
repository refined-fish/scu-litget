use base64::{engine::general_purpose::STANDARD as B64, Engine};
use chacha20poly1305::{
    aead::{Aead, KeyInit},
    ChaCha20Poly1305, Nonce,
};
use rand::RngCore;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::Command;
use zeroize::Zeroize;

use crate::models::{mask_username, AppError};
use crate::paths::{secure_private_file, write_atomic, write_private_atomic, RootPaths};

pub const CONFIG_VERSION: u32 = 1;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BrowserSettings {
    #[serde(default = "default_true")]
    pub headless: bool,
    #[serde(default = "default_challenge_wait")]
    pub challenge_wait_sec: f64,
    #[serde(default = "default_browser_timeout")]
    pub timeout_sec: f64,
}

impl Default for BrowserSettings {
    fn default() -> Self {
        Self {
            headless: true,
            challenge_wait_sec: default_challenge_wait(),
            timeout_sec: default_browser_timeout(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NetworkSettings {
    #[serde(default = "default_network_timeout")]
    pub timeout_sec: f64,
}

impl Default for NetworkSettings {
    fn default() -> Self {
        Self {
            timeout_sec: default_network_timeout(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LoginSettings {
    #[serde(default = "default_true")]
    pub auto: bool,
    #[serde(default = "default_true")]
    pub captcha_ocr: bool,
    #[serde(default = "default_max_failures")]
    pub max_failures: u32,
    #[serde(default = "default_base_cooldown")]
    pub base_cooldown_sec: u64,
}

impl Default for LoginSettings {
    fn default() -> Self {
        Self {
            auto: true,
            captcha_ocr: true,
            max_failures: default_max_failures(),
            base_cooldown_sec: default_base_cooldown(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CacheSettings {
    #[serde(default = "default_cache_max_mb")]
    pub max_mb: u64,
}

impl Default for CacheSettings {
    fn default() -> Self {
        Self {
            max_mb: default_cache_max_mb(),
        }
    }
}

fn default_true() -> bool {
    true
}
fn default_challenge_wait() -> f64 {
    30.0
}
fn default_browser_timeout() -> f64 {
    35.0
}
fn default_network_timeout() -> f64 {
    25.0
}
fn default_max_failures() -> u32 {
    3
}
fn default_base_cooldown() -> u64 {
    300
}
fn default_cache_max_mb() -> u64 {
    500
}

/// Non-sensitive application settings stored in `<ROOT>/config.json`.
/// Credentials are strictly physically separated into `<ROOT>/credentials.enc`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppConfig {
    #[serde(default = "default_version")]
    pub version: u32,
    #[serde(default)]
    pub browser: BrowserSettings,
    #[serde(default)]
    pub network: NetworkSettings,
    #[serde(default)]
    pub login: LoginSettings,
    #[serde(default)]
    pub cache: CacheSettings,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub default_output_dir: Option<String>,
}

fn default_version() -> u32 {
    CONFIG_VERSION
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            version: CONFIG_VERSION,
            browser: BrowserSettings::default(),
            network: NetworkSettings::default(),
            login: LoginSettings::default(),
            cache: CacheSettings::default(),
            default_output_dir: None,
        }
    }
}

impl AppConfig {
    pub fn load(paths: &RootPaths) -> Result<Self, AppError> {
        let cfg_path = paths.config_path();
        if !cfg_path.is_file() {
            return Ok(Self::default());
        }
        let raw = fs::read_to_string(&cfg_path)
            .map_err(|e| AppError::config(format!("读取配置文件 {} 失败：{e}", cfg_path.display())))?;
        let val: Value = serde_json::from_str(&raw).map_err(|e| {
            AppError::config(format!(
                "配置文件 {} JSON 格式损坏：{e}",
                cfg_path.display()
            ))
        })?;

        if let Some(obj) = val.as_object() {
            if obj.contains_key("account") || obj.contains_key("password") || obj.contains_key("username") {
                return Err(AppError::config(format!(
                    "安全红线拦截：配置文件 {} 中包含明文账号或密码字段；凭据须与普通配置物理分离，请移除该字段并使用 `scu-litget init` 加密录入。",
                    cfg_path.display()
                )));
            }
        }

        serde_json::from_value(val).map_err(|e| {
            AppError::config(format!(
                "配置文件 {} 字段类型无效：{e}",
                cfg_path.display()
            ))
        })
    }

    pub fn save(&self, paths: &RootPaths) -> Result<(), AppError> {
        let mut clean = self.clone();
        clean.version = CONFIG_VERSION;
        let bytes = serde_json::to_vec_pretty(&clean)
            .map_err(|e| AppError::config(format!("序列化配置失败：{e}")))?;
        write_atomic(&paths.config_path(), &bytes)
    }

    pub fn resolve_output_dir(&self, cli_output: Option<&str>) -> PathBuf {
        if let Some(o) = cli_output {
            let t = o.trim();
            if !t.is_empty() {
                return crate::paths::expand_tilde(t);
            }
        }
        if let Ok(env_out) = env::var("SCU_LITGET_OUTPUT_DIR") {
            let t = env_out.trim();
            if !t.is_empty() {
                return crate::paths::expand_tilde(t);
            }
        }
        if let Some(def) = &self.default_output_dir {
            if !def.trim().is_empty() {
                return crate::paths::expand_tilde(def);
            }
        }
        PathBuf::from("downloads")
    }
}

#[derive(Clone)]
pub struct PlainCredentials {
    pub username: String,
    pub password: String,
    pub source: &'static str, // "encrypted_store" | "env"
}

impl Drop for PlainCredentials {
    fn drop(&mut self) {
        self.password.zeroize();
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CredentialStatus {
    Configured { masked_username: String, source: &'static str },
    Missing,
    UnreadableOnThisMachine,
}

impl CredentialStatus {
    pub fn to_json(&self) -> Value {
        match self {
            Self::Configured {
                masked_username,
                source,
            } => json!({
                "configured": true,
                "username": masked_username,
                "source": source,
            }),
            Self::Missing => json!({
                "configured": false,
                "reason": "missing",
            }),
            Self::UnreadableOnThisMachine => json!({
                "configured": false,
                "reason": "machine_key_mismatch_or_corrupt",
            }),
        }
    }
}

#[derive(Serialize, Deserialize)]
struct EncryptedCredEnvelope {
    v: u32,
    nonce: String,
    ciphertext: String,
}

#[derive(Serialize, Deserialize)]
struct SecretPayload {
    username: String,
    password: String,
    updated_at: u64,
}

pub fn machine_fingerprint() -> String {
    if cfg!(target_os = "windows") {
        let mut guid = String::new();
        if let Ok(out) = Command::new("reg")
            .args([
                "query",
                r"HKLM\SOFTWARE\Microsoft\Cryptography",
                "/v",
                "MachineGuid",
            ])
            .output()
        {
            let txt = String::from_utf8_lossy(&out.stdout);
            for line in txt.lines() {
                if line.contains("MachineGuid") {
                    if let Some(last) = line.split_whitespace().last() {
                        guid = last.trim().to_string();
                        break;
                    }
                }
            }
        }
        if guid.is_empty() {
            guid = env::var("COMPUTERNAME").unwrap_or_else(|_| "win-host".to_string());
        }
        let user = env::var("USERNAME").unwrap_or_else(|_| "win-user".to_string());
        format!("win:{guid}:{user}")
    } else {
        let mid = fs::read_to_string("/etc/machine-id")
            .or_else(|_| fs::read_to_string("/var/lib/dbus/machine-id"))
            .map(|s| s.trim().to_string())
            .unwrap_or_else(|_| env::var("HOSTNAME").unwrap_or_else(|_| "unix-host".to_string()));
        let user = env::var("USER")
            .or_else(|_| env::var("LOGNAME"))
            .unwrap_or_else(|_| "unix-user".to_string());
        format!("unix:{mid}:{user}")
    }
}

fn derive_cred_key(custom_fingerprint: Option<&str>) -> [u8; 32] {
    let fp = custom_fingerprint
        .map(ToString::to_string)
        .unwrap_or_else(machine_fingerprint);
    let mut hasher = Sha256::new();
    hasher.update(b"scu-litget:local-cred-aead:v1:");
    hasher.update(fp.as_bytes());
    let digest = hasher.finalize();
    let mut key = [0u8; 32];
    key.copy_from_slice(&digest);
    key
}

pub fn save_encrypted_credentials(
    paths: &RootPaths,
    username: &str,
    password: &str,
    custom_fingerprint: Option<&str>,
) -> Result<(), AppError> {
    let clean_user = username.trim();
    if clean_user.is_empty() {
        return Err(AppError::input("学工号不能为空。"));
    }
    if password.is_empty() {
        return Err(AppError::input("密码不能为空。"));
    }

    let mut key = derive_cred_key(custom_fingerprint);
    let cipher = ChaCha20Poly1305::new((&key).into());
    key.zeroize();

    let mut nonce_bytes = [0u8; 12];
    rand::rngs::OsRng.fill_bytes(&mut nonce_bytes);
    let nonce = Nonce::from_slice(&nonce_bytes);

    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let mut plain_json = serde_json::to_vec(&SecretPayload {
        username: clean_user.to_string(),
        password: password.to_string(),
        updated_at: now,
    })
    .map_err(|e| AppError::config(format!("序列化凭据失败：{e}")))?;

    let ciphertext = cipher.encrypt(nonce, plain_json.as_ref()).map_err(|_| {
        plain_json.zeroize();
        AppError::config("加密凭据失败。")
    })?;
    plain_json.zeroize();

    let env_json = serde_json::to_vec_pretty(&EncryptedCredEnvelope {
        v: 1,
        nonce: B64.encode(nonce_bytes),
        ciphertext: B64.encode(ciphertext),
    })
    .map_err(|e| AppError::config(format!("封装加密凭据失败：{e}")))?;

    write_private_atomic(&paths.credentials_path(), &env_json)
}

pub fn load_credentials(
    paths: &RootPaths,
    custom_fingerprint: Option<&str>,
) -> (Option<PlainCredentials>, CredentialStatus) {
    let env_u = env::var("SCU_LITGET_USERNAME").unwrap_or_default().trim().to_string();
    let env_p = env::var("SCU_LITGET_PASSWORD").unwrap_or_default();
    if !env_u.is_empty() && !env_p.is_empty() {
        let masked = mask_username(&env_u);
        return (
            Some(PlainCredentials {
                username: env_u,
                password: env_p,
                source: "env",
            }),
            CredentialStatus::Configured {
                masked_username: masked,
                source: "env",
            },
        );
    }

    let cred_path = paths.credentials_path();
    if !cred_path.is_file() {
        return (None, CredentialStatus::Missing);
    }
    let _ = secure_private_file(&cred_path);

    let Ok(raw) = fs::read_to_string(&cred_path) else {
        return (None, CredentialStatus::UnreadableOnThisMachine);
    };
    let Ok(env_obj) = serde_json::from_str::<EncryptedCredEnvelope>(&raw) else {
        return (None, CredentialStatus::UnreadableOnThisMachine);
    };
    let (Ok(nonce_vec), Ok(ct_vec)) = (B64.decode(env_obj.nonce), B64.decode(env_obj.ciphertext))
    else {
        return (None, CredentialStatus::UnreadableOnThisMachine);
    };
    if nonce_vec.len() != 12 {
        return (None, CredentialStatus::UnreadableOnThisMachine);
    }

    let mut key = derive_cred_key(custom_fingerprint);
    let cipher = ChaCha20Poly1305::new((&key).into());
    key.zeroize();

    let Ok(mut decrypted) = cipher.decrypt(Nonce::from_slice(&nonce_vec), ct_vec.as_ref()) else {
        return (None, CredentialStatus::UnreadableOnThisMachine);
    };
    let parsed = serde_json::from_slice::<SecretPayload>(&decrypted);
    decrypted.zeroize();

    match parsed {
        Ok(mut payload) if !payload.username.trim().is_empty() && !payload.password.is_empty() => {
            let masked = mask_username(&payload.username);
            let creds = PlainCredentials {
                username: payload.username.trim().to_string(),
                password: std::mem::take(&mut payload.password),
                source: "encrypted_store",
            };
            (
                Some(creds),
                CredentialStatus::Configured {
                    masked_username: masked,
                    source: "encrypted_store",
                },
            )
        }
        _ => (None, CredentialStatus::UnreadableOnThisMachine),
    }
}

pub fn delete_credentials(paths: &RootPaths) {
    let p = paths.credentials_path();
    if p.is_file() {
        let _ = fs::write(&p, [0u8; 64]);
        let _ = fs::remove_file(&p);
    }
}
