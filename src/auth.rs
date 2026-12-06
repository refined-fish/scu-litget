use base64::{engine::general_purpose::STANDARD as B64, Engine};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::io::{self, BufRead, IsTerminal, Write};
use std::sync::OnceLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use url::Url;
use zeroize::Zeroize;

use crate::config::{delete_credentials, load_credentials, save_encrypted_credentials, AppConfig};
use crate::models::{default_browser_ua, mask_phone, mask_username, AppError};
use crate::paths::{secure_private_file, write_atomic, write_private_atomic, RootPaths};
use crate::sm2;
use crate::webvpn::{from_webvpn_url, SCU_ID_HOST, WEBVPN_HOST};

const WEBVPN_AUTH_LIST_URL: &str = "https://webvpn.scu.edu.cn/api/access/authentication/list";
const WEBVPN_AUTH_START_URL: &str = "https://webvpn.scu.edu.cn/api/access/auth/start";
const WEBVPN_AUTH_FINISH_URL: &str = "https://webvpn.scu.edu.cn/api/access/auth/finish";
const WEBVPN_NAV_CUSTOM_URL: &str = "https://webvpn.scu.edu.cn/api/access/nav/custom";
const WEBVPN_NAV_SITES_URL: &str = "https://webvpn.scu.edu.cn/api/access/nav/site-list";
const WEBVPN_USER_INFO_URL: &str = "https://webvpn.scu.edu.cn/api/access/user/info";
const WEBVPN_CAS_EXTERNAL_ID: &str = "fNr3T4h3";

const SCU_IDAAS_CLIENT_ID: &str = "1371cbeda563697537f28d99b4744a973uDKtgYqL5B";
const SCU_IDAAS_ENTERPRISE_ID: &str = "scdx";
const PUBLIC_API_PREFIX: &str = "/api/public/bff/v1.2";
const SESSION_CHECK_TTL_SECS: u64 = 45;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StoredCookie {
    pub name: String,
    pub value: String,
    pub domain: String,
    #[serde(default = "default_slash")]
    pub path: String,
    #[serde(default = "default_neg_one")]
    pub expires: f64,
    #[serde(rename = "httpOnly", default)]
    pub http_only: bool,
    #[serde(default)]
    pub secure: bool,
    #[serde(rename = "sameSite", default = "default_lax")]
    pub same_site: String,
}

fn default_slash() -> String {
    "/".to_string()
}
fn default_neg_one() -> f64 {
    -1.0
}
fn default_lax() -> String {
    "Lax".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct StorageState {
    #[serde(default)]
    pub cookies: Vec<StoredCookie>,
    #[serde(default)]
    pub origins: Vec<Value>,
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn now_secs_f64() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn is_interactive_tty() -> bool {
    io::stdin().is_terminal() && io::stderr().is_terminal()
}

pub fn load_storage_state(paths: &RootPaths) -> StorageState {
    let p = paths.storage_state_path();
    if !p.is_file() {
        return StorageState::default();
    }
    let _ = secure_private_file(&p);
    fs::read_to_string(&p)
        .ok()
        .and_then(|s| serde_json::from_str::<StorageState>(&s).ok())
        .unwrap_or_default()
}

pub fn save_storage_state(paths: &RootPaths, state: &StorageState) -> Result<(), AppError> {
    let bytes = serde_json::to_vec_pretty(state)
        .map_err(|e| AppError::config(format!("序列化会话状态失败：{e}")))?;
    write_private_atomic(&paths.storage_state_path(), &bytes)?;
    let _ = fs::remove_file(paths.session_check_path());
    Ok(())
}

#[derive(Clone, Default)]
struct CookieBag {
    map: HashMap<(String, String, String), StoredCookie>,
}

impl CookieBag {
    fn from_state(state: &StorageState) -> Self {
        let now = now_secs_f64();
        let mut map = HashMap::new();
        for c in &state.cookies {
            if c.name.is_empty() || c.domain.is_empty() {
                continue;
            }
            if c.expires > 0.0 && c.expires < now {
                continue;
            }
            let mut fixed = c.clone();
            if fixed.name == "webvpn-token" && !fixed.domain.starts_with('.') {
                fixed.domain = format!(".{}", fixed.domain.to_lowercase());
            }
            let key = (
                fixed.domain.trim_start_matches('.').to_lowercase(),
                fixed.path.clone(),
                fixed.name.clone(),
            );
            map.insert(key, fixed);
        }
        Self { map }
    }

    fn clear_host(&mut self, target_host: &str) {
        let target = target_host.trim_start_matches('.').to_lowercase();
        self.map.retain(|(dom, _, _), _| {
            !(dom == &target || dom.ends_with(&format!(".{target}")))
        });
    }

    fn cookie_header_for(&self, url: &Url) -> Option<String> {
        let host = url.host_str()?.to_lowercase();
        let path = url.path();
        let now = now_secs_f64();
        let mut pairs = Vec::new();
        for c in self.map.values() {
            if c.expires > 0.0 && c.expires < now {
                continue;
            }
            let dom = c.domain.trim_start_matches('.').to_lowercase();
            let host_ok = host == dom || host.ends_with(&format!(".{dom}"));
            let path_ok = path.starts_with(&c.path);
            if host_ok && path_ok {
                pairs.push(format!("{}={}", c.name, c.value));
            }
        }
        if pairs.is_empty() {
            None
        } else {
            Some(pairs.join("; "))
        }
    }

    fn ingest_response_cookies(&mut self, req_url: &Url, headers: &reqwest::header::HeaderMap) {
        let Some(default_host) = req_url.host_str().map(|s| s.to_lowercase()) else {
            return;
        };
        for val in headers.get_all(reqwest::header::SET_COOKIE) {
            let Ok(raw) = val.to_str() else {
                continue;
            };
            let mut parts = raw.split(';');
            let Some(nv) = parts.next() else {
                continue;
            };
            let Some((name_raw, val_raw)) = nv.split_once('=') else {
                continue;
            };
            let name = name_raw.trim().to_string();
            let value = val_raw.trim().to_string();
            if name.is_empty() {
                continue;
            }

            let mut domain = default_host.clone();
            let mut path = "/".to_string();
            let mut expires = -1.0f64;
            let mut http_only = false;
            let mut secure = req_url.scheme() == "https";

            for attr in parts {
                let a = attr.trim();
                let low = a.to_lowercase();
                if low == "httponly" {
                    http_only = true;
                } else if low == "secure" {
                    secure = true;
                } else if let Some((k, v)) = a.split_once('=') {
                    let kl = k.trim().to_lowercase();
                    let vt = v.trim();
                    if kl == "domain" && !vt.is_empty() {
                        domain = format!(".{}", vt.trim_start_matches('.').to_lowercase());
                    } else if kl == "path" && !vt.is_empty() {
                        path = vt.to_string();
                    } else if kl == "max-age" {
                        if let Ok(sec) = vt.parse::<i64>() {
                            if sec <= 0 {
                                expires = 1.0;
                            } else {
                                expires = now_secs_f64() + sec as f64;
                            }
                        }
                    }
                }
            }

            let key = (
                domain.trim_start_matches('.').to_lowercase(),
                path.clone(),
                name.clone(),
            );
            if expires == 1.0 || value.is_empty() && raw.to_lowercase().contains("max-age=0") {
                self.map.remove(&key);
            } else {
                self.map.insert(
                    key,
                    StoredCookie {
                        name,
                        value,
                        domain,
                        path,
                        expires,
                        http_only,
                        secure,
                        same_site: "Lax".to_string(),
                    },
                );
            }
        }
    }

    fn merge_into_state(&self, mut existing: StorageState) -> StorageState {
        let mut combined: HashMap<(String, String, String), StoredCookie> = HashMap::new();
        let now = now_secs_f64();
        for mut c in existing.cookies.drain(..) {
            if c.expires > 0.0 && c.expires < now {
                continue;
            }
            if c.name == "webvpn-token" && !c.domain.starts_with('.') {
                c.domain = format!(".{}", c.domain.to_lowercase());
            }
            combined.insert(
                (
                    c.domain.trim_start_matches('.').to_lowercase(),
                    c.path.clone(),
                    c.name.clone(),
                ),
                c,
            );
        }
        for (k, v) in &self.map {
            combined.insert(k.clone(), v.clone());
        }
        existing.cookies = combined.into_values().collect();
        existing
    }
}

// --------------------------------------------------------------------------- Circuit Breaker / Anti-Lockout

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct AuthFailureState {
    pub consecutive_failures: u32,
    pub blocked_until: u64,
    pub last_reason: String,
    pub updated_at: u64,
}

pub fn read_failure_state(paths: &RootPaths) -> AuthFailureState {
    fs::read_to_string(paths.auth_failure_path())
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

pub fn cooldown_remaining_secs(paths: &RootPaths) -> u64 {
    let st = read_failure_state(paths);
    st.blocked_until.saturating_sub(now_secs())
}

pub fn record_auth_failure(paths: &RootPaths, config: &AppConfig, reason: &str) {
    let mut st = read_failure_state(paths);
    let now = now_secs();
    st.consecutive_failures = st.consecutive_failures.saturating_add(1);
    st.last_reason = reason.to_string();
    st.updated_at = now;

    let base = config.login.base_cooldown_sec.max(60);
    let threshold = config.login.max_failures.max(1);

    let cooldown = if matches!(reason, "invalid_credentials" | "account_locked") {
        let exp = st.consecutive_failures.saturating_sub(1).min(4);
        (base.saturating_mul(1u64 << exp)).min(3600)
    } else if st.consecutive_failures >= threshold {
        let exp = (st.consecutive_failures - threshold).min(4);
        (base.saturating_mul(1u64 << exp)).min(3600)
    } else {
        0
    };
    if cooldown > 0 {
        st.blocked_until = now.saturating_add(cooldown);
    }
    if let Ok(bytes) = serde_json::to_vec_pretty(&st) {
        let _ = write_atomic(&paths.auth_failure_path(), &bytes);
    }
}

pub fn clear_auth_failure(paths: &RootPaths) {
    let _ = fs::remove_file(paths.auth_failure_path());
}

// --------------------------------------------------------------------------- Token & Device ID

fn load_idaas_token(paths: &RootPaths) -> Option<String> {
    let p = paths.idaas_token_path();
    if !p.is_file() {
        return None;
    }
    let _ = secure_private_file(&p);
    let raw = fs::read_to_string(&p).ok()?;
    let v: Value = serde_json::from_str(&raw).ok()?;
    v.get("access_token")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
}

fn save_idaas_token(paths: &RootPaths, token: &str) {
    let clean = token.trim();
    if clean.is_empty() {
        return;
    }
    let payload = json!({
        "access_token": clean,
        "saved_at": now_secs(),
    });
    if let Ok(bytes) = serde_json::to_vec_pretty(&payload) {
        let _ = write_private_atomic(&paths.idaas_token_path(), &bytes);
    }
}

pub fn clear_idaas_token(paths: &RootPaths) {
    let _ = fs::remove_file(paths.idaas_token_path());
}

fn get_device_id(paths: &RootPaths) -> String {
    let p = paths.device_id_path();
    if let Ok(s) = fs::read_to_string(&p) {
        let t = s.trim();
        if t.len() >= 16 {
            return t.to_string();
        }
    }
    let mut rnd = [0u8; 16];
    use rand::RngCore;
    rand::rngs::OsRng.fill_bytes(&mut rnd);
    let id = hex::encode(rnd);
    let _ = write_atomic(&p, id.as_bytes());
    id
}

pub fn auth_hint_for_reason(reason: &str) -> String {
    match reason {
        "credentials_missing" | "init_required" => {
            "尚未完成机构凭据初始化。请在交互终端运行 `scu-litget init`（或通过 `--username <学工号> --password-stdin` 非交互录入）。".to_string()
        }
        "cooldown_active" | "credentials_rejected_recently" => {
            "机构认证连续失败已触发防锁号冷却保护，已暂停后台自动重试；请等待冷却结束或在交互终端运行 `scu-litget auth login` 人工核验。".to_string()
        }
        "invalid_credentials" => {
            "已保存的学工号或密码校验未通过。请运行 `scu-litget init --force` 更新凭据。".to_string()
        }
        "captcha_required" => {
            "统一身份认证当前要求人工输入图形验证码，请在交互终端运行 `scu-litget auth login` 完成一次登录。".to_string()
        }
        "two_factor_required" => {
            "统一身份认证要求完成二次验证（短信或动态口令），请本人在交互终端运行 `scu-litget auth login` 完成一次认证。".to_string()
        }
        "password_change_required" | "account_locked" => {
            "账号需先在 https://id.scu.edu.cn 完成改密或解锁后再重试登录。".to_string()
        }
        _ => {
            "请在交互终端运行 `scu-litget init` 或 `scu-litget auth login` 建立机构会话后重试。".to_string()
        }
    }
}

// --------------------------------------------------------------------------- Direct HTTP Client Helpers

fn build_scu_http_client(timeout_sec: f64) -> Result<reqwest::Client, AppError> {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs_f64(timeout_sec.clamp(4.0, 60.0)))
        .user_agent(default_browser_ua())
        .build()
        .map_err(|e| AppError::service(format!("创建机构认证 HTTP 客户端失败：{e}")))
}

async fn send_with_bag(
    client: &reqwest::Client,
    bag: &mut CookieBag,
    method: reqwest::Method,
    url_str: &str,
    extra_headers: &[(&str, String)],
    body_bytes: Option<Vec<u8>>,
) -> Result<(u16, reqwest::header::HeaderMap, String, Url), reqwest::Error> {
    let parsed_url = Url::parse(url_str).expect("valid url");
    let mut req = client.request(method, parsed_url.clone());
    if let Some(cookie_hdr) = bag.cookie_header_for(&parsed_url) {
        req = req.header(reqwest::header::COOKIE, cookie_hdr);
    }
    for (k, v) in extra_headers {
        req = req.header(*k, v.as_str());
    }
    if let Some(b) = body_bytes {
        req = req
            .header(reqwest::header::CONTENT_LENGTH, b.len().to_string())
            .body(b);
    }
    let resp = req.send().await?;
    let status = resp.status().as_u16();
    let final_url = resp.url().clone();
    let headers = resp.headers().clone();
    bag.ingest_response_cookies(&final_url, &headers);
    let text = resp.text().await.unwrap_or_default();
    Ok((status, headers, text, final_url))
}

fn parse_json_obj(raw: &str) -> Value {
    serde_json::from_str::<Value>(raw)
        .ok()
        .filter(|v| v.is_object())
        .unwrap_or_else(|| json!({}))
}

fn api_ok(v: &Value) -> bool {
    if v.get("success") == Some(&Value::Bool(false)) {
        return false;
    }
    let code_str = v
        .get("code")
        .map(|c| match c {
            Value::String(s) => s.clone(),
            Value::Number(n) => n.to_string(),
            _ => String::new(),
        })
        .unwrap_or_default();
    if code_str == "200" || code_str == "0" {
        return true;
    }
    v.get("success") == Some(&Value::Bool(true)) && code_str.is_empty()
}

fn extract_ticket(url_str: &str, callback_url: &str) -> Option<String> {
    let u = Url::parse(url_str).ok()?;
    let cb = Url::parse(callback_url).ok()?;
    if !url_str.starts_with(callback_url) && !u.path().starts_with(cb.path()) {
        return None;
    }
    for (k, v) in u.query_pairs() {
        if k == "ticket" && !v.is_empty() {
            return Some(v.into_owned());
        }
    }
    None
}

async fn follow_cas_redirects(
    client: &reqwest::Client,
    bag: &mut CookieBag,
    start_url: &str,
    callback_url: &str,
) -> Result<(Option<String>, String, Url), reqwest::Error> {
    let mut curr = start_url.to_string();
    let mut last_body = String::new();
    let mut last_url = Url::parse(start_url).unwrap();

    for _ in 0..12 {
        if let Some(t) = extract_ticket(&curr, callback_url) {
            return Ok((Some(t), last_body, last_url));
        }
        let (status, headers, body, final_u) =
            send_with_bag(client, bag, reqwest::Method::GET, &curr, &[], None).await?;
        last_body = body;
        last_url = final_u;

        if let Some(t) = extract_ticket(last_url.as_str(), callback_url) {
            return Ok((Some(t), last_body, last_url));
        }

        if matches!(status, 301 | 302 | 303 | 307 | 308) {
            if let Some(loc) = headers
                .get(reqwest::header::LOCATION)
                .and_then(|v| v.to_str().ok())
            {
                let safe_loc = loc.replace(' ', "%20");
                let next_u = last_url
                    .join(&safe_loc)
                    .map(|u| u.to_string())
                    .unwrap_or(safe_loc);
                if let Some(t) = extract_ticket(&next_u, callback_url) {
                    return Ok((Some(t), last_body, last_url));
                }
                curr = next_u;
                continue;
            }
        }
        break;
    }
    Ok((None, last_body, last_url))
}

async fn check_webvpn_alive_remote(client: &reqwest::Client, bag: &mut CookieBag) -> bool {
    let Ok((status, _, text, _)) = send_with_bag(
        client,
        bag,
        reqwest::Method::GET,
        WEBVPN_NAV_CUSTOM_URL,
        &[("Accept", "application/json".to_string())],
        None,
    )
    .await
    else {
        return false;
    };
    if status != 200 {
        return false;
    }
    let v = parse_json_obj(&text);
    v.get("code").and_then(Value::as_i64) == Some(0)
}

pub async fn check_webvpn_session_cached(paths: &RootPaths) -> bool {
    let state_path = paths.storage_state_path();
    let Ok(meta) = fs::metadata(&state_path) else {
        return false;
    };
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0);

    if let Ok(chk_raw) = fs::read_to_string(paths.session_check_path()) {
        if let Ok(chk) = serde_json::from_str::<Value>(&chk_raw) {
            let saved_mtime = chk.get("state_mtime").and_then(Value::as_u64).unwrap_or(0);
            let checked_at = chk.get("checked_at").and_then(Value::as_u64).unwrap_or(0);
            let alive = chk.get("alive").and_then(Value::as_bool).unwrap_or(false);
            if saved_mtime == mtime && now_secs().saturating_sub(checked_at) < SESSION_CHECK_TTL_SECS {
                return alive;
            }
        }
    }

    let state = load_storage_state(paths);
    let mut bag = CookieBag::from_state(&state);
    let Ok(client) = build_scu_http_client(4.0) else {
        return false;
    };
    let alive = check_webvpn_alive_remote(&client, &mut bag).await;
    let stamp = json!({
        "state_mtime": mtime,
        "checked_at": now_secs(),
        "alive": alive,
    });
    if let Ok(bytes) = serde_json::to_vec(&stamp) {
        let _ = write_atomic(&paths.session_check_path(), &bytes);
    }
    alive
}

async fn start_webvpn_cas(
    client: &reqwest::Client,
    bag: &mut CookieBag,
) -> Result<(String, String, String), AppError> {
    let mut ext_id = WEBVPN_CAS_EXTERNAL_ID.to_string();
    if let Ok((200, _, txt, _)) =
        send_with_bag(client, bag, reqwest::Method::GET, WEBVPN_AUTH_LIST_URL, &[], None).await
    {
        let v = parse_json_obj(&txt);
        if let Some(arr) = v
            .get("data")
            .and_then(|d| d.get("list"))
            .and_then(Value::as_array)
        {
            for item in arr {
                if item.get("authType").and_then(Value::as_i64) == Some(4) {
                    if let Some(id) = item.get("externalId").and_then(Value::as_str) {
                        ext_id = id.to_string();
                        break;
                    }
                }
            }
        }
    }

    let callback_url = format!("https://{WEBVPN_HOST}/callback/cas/{ext_id}");
    let req_body = serde_json::to_vec(&json!({
        "externalId": ext_id,
        "data": serde_json::to_string(&json!({"callbackUrl": callback_url})).unwrap(),
    }))
    .unwrap();
    let (status, _, txt, _) = send_with_bag(
        client,
        bag,
        reqwest::Method::POST,
        WEBVPN_AUTH_START_URL,
        &[("Content-Type", "application/json".to_string())],
        Some(req_body),
    )
    .await
    .map_err(|e| AppError::service(format!("连接川大 WebVPN 认证入口失败：{e}")))?;

    let v = parse_json_obj(&txt);
    let login_url = v
        .get("data")
        .and_then(|d| d.get("action"))
        .and_then(|a| a.get("login_url"))
        .and_then(Value::as_str)
        .map(ToString::to_string);

    if v.get("code").and_then(Value::as_i64) != Some(0) || login_url.is_none() {
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "webvpn_auth_start_failed".to_string(),
            message: format!("WebVPN 拒绝发起统一认证（HTTP {status}）。"),
            hint: Some(auth_hint_for_reason("webvpn_auth_start_failed")),
            retry_after_sec: None,
        });
    }
    Ok((ext_id, callback_url, login_url.unwrap()))
}

async fn finish_webvpn_cas(
    paths: &RootPaths,
    client: &reqwest::Client,
    bag: &mut CookieBag,
    ext_id: &str,
    callback_url: &str,
    ticket: &str,
) -> Result<usize, AppError> {
    let inner = serde_json::to_string(&json!({
        "callbackUrl": callback_url,
        "ticket": ticket,
        "deviceId": get_device_id(paths),
    }))
    .unwrap();
    let body = serde_json::to_vec(&json!({
        "externalId": ext_id,
        "data": inner,
    }))
    .unwrap();
    let (status, _, txt, _) = send_with_bag(
        client,
        bag,
        reqwest::Method::POST,
        WEBVPN_AUTH_FINISH_URL,
        &[
            ("Content-Type", "application/json".to_string()),
            ("Referer", format!("{callback_url}?ticket={ticket}")),
        ],
        Some(body),
    )
    .await
    .map_err(|e| AppError::service(format!("提交 WebVPN CAS 票据失败：{e}")))?;

    let v = parse_json_obj(&txt);
    if v.get("code").and_then(Value::as_i64) != Some(0) {
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "webvpn_callback_failed".to_string(),
            message: format!("WebVPN 票据校验未通过（HTTP {status}）。"),
            hint: Some(auth_hint_for_reason("webvpn_callback_failed")),
            retry_after_sec: None,
        });
    }

    if !check_webvpn_alive_remote(client, bag).await {
        if let Ok((200, _, utxt, _)) = send_with_bag(
            client,
            bag,
            reqwest::Method::GET,
            WEBVPN_USER_INFO_URL,
            &[("Accept", "application/json".to_string())],
            None,
        )
        .await
        {
            let uv = parse_json_obj(&utxt);
            if let Some(udata) = uv.get("data").and_then(Value::as_object) {
                if udata.get("needChangePwd").and_then(Value::as_bool) == Some(true) {
                    return Err(AppError::AuthRequired {
                        kind: "scu_auth_required",
                        reason: "password_change_required".to_string(),
                        message: "川大网关要求先修改初始密码。".to_string(),
                        hint: Some(auth_hint_for_reason("password_change_required")),
                        retry_after_sec: None,
                    });
                }
            }
        }
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "webvpn_session_invalid".to_string(),
            message: "WebVPN 回调已完成但会话未激活。".to_string(),
            hint: Some(auth_hint_for_reason("webvpn_session_invalid")),
            retry_after_sec: None,
        });
    }

    // Refresh library site list cache best-effort
    let mut site_count = 0usize;
    if let Ok((200, _, stxt, _)) = send_with_bag(
        client,
        bag,
        reqwest::Method::GET,
        WEBVPN_NAV_SITES_URL,
        &[("Accept", "application/json".to_string())],
        None,
    )
    .await
    {
        let sv = parse_json_obj(&stxt);
        if let Some(arr) = sv.get("data").and_then(Value::as_array) {
            site_count = arr.len();
            if let Ok(bytes) = serde_json::to_vec(&arr) {
                let _ = write_atomic(&paths.site_list_path(), &bytes);
            }
        }
    }

    let merged = bag.merge_into_state(load_storage_state(paths));
    save_storage_state(paths, &merged)?;
    clear_auth_failure(paths);
    Ok(site_count)
}

fn id_api_headers(origin: &str, bearer: Option<&str>) -> Vec<(&'static str, String)> {
    let mut h = vec![
        ("Accept", "application/json, text/plain, */*".to_string()),
        ("Content-Type", "application/json;charset=UTF-8".to_string()),
        ("Origin", origin.to_string()),
        ("Referer", format!("{origin}/frontend/login")),
    ];
    if let Some(tok) = bearer {
        h.push(("Authorization", format!("Bearer {tok}")));
    }
    h
}

async fn save_idaas_session_cookie(
    client: &reqwest::Client,
    bag: &mut CookieBag,
    origin: &str,
    access_token: &str,
) -> (bool, bool) {
    let hdrs = id_api_headers(origin, Some(access_token));
    let Ok((status, _, txt, _)) = send_with_bag(
        client,
        bag,
        reqwest::Method::POST,
        &format!("{origin}/api/bff/v1.2/commons/session/save"),
        &hdrs,
        Some(b"{}".to_vec()),
    )
    .await
    else {
        return (false, false);
    };
    let v = parse_json_obj(&txt);
    let expired = status == 401
        || status == 403
        || v.get("error")
            .and_then(Value::as_str)
            .map(|s| s.eq_ignore_ascii_case("invalid_token"))
            .unwrap_or(false);
    (api_ok(&v) && !expired, expired)
}

pub async fn http_sso_renew(paths: &RootPaths, config: &AppConfig) -> bool {
    let saved_token = load_idaas_token(paths);
    if !paths.storage_state_path().is_file() && saved_token.is_none() {
        return false;
    }
    let Ok(client) = build_scu_http_client(config.network.timeout_sec.min(8.0)) else {
        return false;
    };
    let mut bag = CookieBag::from_state(&load_storage_state(paths));
    let Ok((ext_id, cb_url, raw_login_url)) = start_webvpn_cas(&client, &mut bag).await else {
        return false;
    };
    let cas_url = from_webvpn_url(&raw_login_url);

    if let Ok((Some(ticket), _, _)) =
        follow_cas_redirects(&client, &mut bag, &cas_url, &cb_url).await
    {
        if finish_webvpn_cas(paths, &client, &mut bag, &ext_id, &cb_url, &ticket)
            .await
            .is_ok()
        {
            return true;
        }
    }

    if let Some(tok) = saved_token {
        if let Ok(u) = Url::parse(&cas_url) {
            let origin = format!("{}://{}", u.scheme(), u.host_str().unwrap_or(SCU_ID_HOST));
            let (ok, expired) = save_idaas_session_cookie(&client, &mut bag, &origin, &tok).await;
            if expired {
                clear_idaas_token(paths);
            } else if ok {
                if let Ok((Some(ticket), _, _)) =
                    follow_cas_redirects(&client, &mut bag, &cas_url, &cb_url).await
                {
                    if finish_webvpn_cas(paths, &client, &mut bag, &ext_id, &cb_url, &ticket)
                        .await
                        .is_ok()
                    {
                        return true;
                    }
                }
            }
        }
    }
    false
}

/// Render a PNG captcha into 24-bit ANSI half-block characters on `stderr` (pure Rust, zero Python needed).
pub fn render_png_ansi_stderr(png_bytes: &[u8]) {
    let decoder = png::Decoder::new(png_bytes);
    let Ok(mut reader) = decoder.read_info() else {
        eprintln!("[scu-litget] 无法在终端直接解码验证码图片。");
        return;
    };
    let mut buf = vec![0u8; reader.output_buffer_size()];
    let Ok(info) = reader.next_frame(&mut buf) else {
        return;
    };
    let w = info.width as usize;
    let h = info.height as usize;
    let bytes = &buf[..info.buffer_size()];
    let step = (w / 72).max(1);

    let get_rgb = |x: usize, y: usize| -> (u8, u8, u8) {
        if x >= w || y >= h {
            return (255, 255, 255);
        }
        match info.color_type {
            png::ColorType::Rgba => {
                let i = (y * w + x) * 4;
                let a = bytes[i + 3] as u16;
                let blend = |c: u8| -> u8 { (((c as u16) * a + 255 * (255 - a)) / 255) as u8 };
                (blend(bytes[i]), blend(bytes[i + 1]), blend(bytes[i + 2]))
            }
            png::ColorType::Rgb => {
                let i = (y * w + x) * 3;
                (bytes[i], bytes[i + 1], bytes[i + 2])
            }
            png::ColorType::Grayscale => {
                let v = bytes[y * w + x];
                (v, v, v)
            }
            png::ColorType::GrayscaleAlpha => {
                let i = (y * w + x) * 2;
                let a = bytes[i + 1] as u16;
                let v = (((bytes[i] as u16) * a + 255 * (255 - a)) / 255) as u8;
                (v, v, v)
            }
            _ => (255, 255, 255),
        }
    };

    let mut y = 0usize;
    while y < h {
        let mut row = String::new();
        let mut x = 0usize;
        while x < w {
            let (r1, g1, b1) = get_rgb(x, y);
            let (r2, g2, b2) = get_rgb(x, y + step);
            row.push_str(&format!(
                "\x1b[38;2;{r1};{g1};{b1}m\x1b[48;2;{r2};{g2};{b2}m\u{2580}"
            ));
            x += step;
        }
        row.push_str("\x1b[0m");
        eprintln!("{row}");
        y += 2 * step;
    }
}

pub fn prompt_stderr(prompt: &str) -> Result<String, AppError> {
    eprint!("{prompt}");
    let _ = io::stderr().flush();
    let mut line = String::new();
    let n = io::stdin()
        .lock()
        .read_line(&mut line)
        .map_err(|e| AppError::service(format!("读取终端输入失败：{e}")))?;
    if n == 0 {
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "input_closed".to_string(),
            message: "终端输入流已结束，操作已取消。".to_string(),
            hint: None,
            retry_after_sec: None,
        });
    }
    Ok(line.trim().to_string())
}

/// Print password prompt via `stderr` (`WriteConsoleW` UTF-16 on Windows, avoiding `rpassword::prompt_password`'s
/// raw UTF-8 `WriteFile("CONOUT$")` mojibake under GBK CP936 consoles) and read hidden input from TTY.
fn prompt_hidden_password_stderr(prompt: &str) -> io::Result<String> {
    eprint!("{prompt}");
    io::stderr().flush()?;
    rpassword::read_password()
}

pub fn read_password_from_stdin_or_tty(
    password_stdin: bool,
    prompt: &str,
) -> Result<String, AppError> {
    if password_stdin {
        let mut line = String::new();
        let n = io::stdin()
            .lock()
            .read_line(&mut line)
            .map_err(|e| AppError::input(format!("读取标准输入密码失败：{e}")))?;
        if n == 0 {
            return Err(AppError::input(
                "`--password-stdin` 未从标准输入读取到密码内容。",
            ));
        }
        let pwd = line.trim_end_matches(&['\r', '\n'][..]).to_string();
        if pwd.is_empty() {
            return Err(AppError::input("密码不能为空。"));
        }
        return Ok(pwd);
    }
    if is_interactive_tty() {
        let pwd = prompt_hidden_password_stderr(prompt)
            .map_err(|e| AppError::input(format!("读取交互密码失败：{e}")))?;
        if pwd.is_empty() {
            return Err(AppError::input("密码不能为空。"));
        }
        return Ok(pwd);
    }
    Err(AppError::input_with_hint(
        "非交互环境下录入密码必须通过 `--password-stdin` 从标准输入管道传入（严禁命令行参数明文传密）。",
        "示例：echo <密码> | scu-litget auth save --username <学工号> --password-stdin",
    ))
}

fn login_error_detail(v: &Value) -> String {
    if let Some(d) = v.get("data").and_then(Value::as_object) {
        for k in ["error_description", "error", "msg"] {
            if let Some(s) = d.get(k).and_then(Value::as_str).filter(|s| !s.is_empty()) {
                return s.to_string();
            }
        }
    }
    for k in ["message", "msg", "error"] {
        if let Some(s) = v.get(k).and_then(Value::as_str).filter(|s| !s.is_empty()) {
            return s.to_string();
        }
    }
    String::new()
}

async fn interactive_two_factor(
    client: &reqwest::Client,
    bag: &mut CookieBag,
    origin: &str,
    access_token: &str,
    enterprise_id: &str,
    app_key: &str,
    app_target: bool,
) -> Result<(), AppError> {
    if !is_interactive_tty() {
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "two_factor_required".to_string(),
            message: "统一身份认证要求二次验证（短信或动态口令），非交互环境已快速失败。".to_string(),
            hint: Some(auth_hint_for_reason("two_factor_required")),
            retry_after_sec: None,
        });
    }

    let hdrs = id_api_headers(origin, Some(access_token));
    let sel_url = if app_target {
        format!("{origin}/api/bff/v1.2/2factor/select?twoFactoryTarget=APPLICATION_TWO_FACTORY")
    } else {
        format!("{origin}/api/bff/v1.2/2factor/select")
    };
    let (_, _, sel_txt, _) = send_with_bag(client, bag, reqwest::Method::GET, &sel_url, &hdrs, None)
        .await
        .map_err(|e| AppError::service(format!("查询二次认证方式失败：{e}")))?;
    let sel_v = parse_json_obj(&sel_txt);
    let Some(sel_data) = sel_v.get("data").and_then(Value::as_object) else {
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "two_factor_required".to_string(),
            message: "无法获取二次认证配置。".to_string(),
            hint: Some(auth_hint_for_reason("two_factor_required")),
            retry_after_sec: None,
        });
    };

    let is_app_otp = sel_data.get("isApp2Factor").and_then(Value::as_bool) == Some(true);
    let bind_phone = sel_data.get("bindPhoneNumber").and_then(Value::as_bool) == Some(true);
    let has_device = sel_data.get("hasCurrentDevice").and_then(Value::as_bool) == Some(true);
    let verify_code = sel_data
        .get("verifyCode")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let form_dto = sel_data.get("formDto").cloned().unwrap_or_else(|| json!({}));

    if !is_app_otp {
        if !bind_phone {
            return Err(AppError::AuthRequired {
                kind: "scu_auth_required",
                reason: "two_factor_required".to_string(),
                message: "账号开启了短信二次认证但尚未绑定手机号。".to_string(),
                hint: Some("请先在浏览器登录 https://id.scu.edu.cn 绑定手机号。".to_string()),
                retry_after_sec: None,
            });
        }
        let mut masked_phone = String::new();
        if let Ok((_, _, utxt, _)) = send_with_bag(
            client,
            bag,
            reqwest::Method::GET,
            &format!("{origin}/api/bff/v1.2/2factor/sms/idv/user_info"),
            &hdrs,
            None,
        )
        .await
        {
            if let Some(p) = parse_json_obj(&utxt)
                .get("data")
                .and_then(|d| d.get("phoneNumber"))
                .and_then(Value::as_str)
            {
                masked_phone = mask_phone(p);
            }
        }
        let mut sms_payload = json!({ "access_token": access_token });
        if app_target && !app_key.is_empty() {
            sms_payload["twoFactoryTarget"] = json!("APPLICATION_TWO_FACTORY");
            sms_payload["key"] = json!(app_key);
        }
        let _ = send_with_bag(
            client,
            bag,
            reqwest::Method::POST,
            &format!("{origin}/api/bff/v1.2/2factor/send_sms"),
            &hdrs,
            Some(serde_json::to_vec(&sms_payload).unwrap()),
        )
        .await;
        let desc = if masked_phone.is_empty() {
            "绑定手机".to_string()
        } else {
            format!("手机 {masked_phone}")
        };
        eprintln!("[scu-litget] 统一身份认证要求短信二次验证，验证码已发送至{desc}。");
    } else {
        eprintln!("[scu-litget] 统一身份认证要求手机动态口令二次验证。");
    }

    for attempt in 1..=4 {
        let prompt = if !is_app_otp {
            "请输入短信验证码（输入 r 重发，回车取消）: "
        } else if has_device && !verify_code.is_empty() {
            "请输入 6 位动态口令（或手机确认后输入 c，回车取消）: "
        } else {
            "请输入 6 位动态口令（回车取消）: "
        };
        let ans = prompt_stderr(prompt)?;
        if ans.is_empty() {
            return Err(AppError::AuthRequired {
                kind: "scu_auth_required",
                reason: "two_factor_required".to_string(),
                message: "已取消二次验证。".to_string(),
                hint: Some(auth_hint_for_reason("two_factor_required")),
                retry_after_sec: None,
            });
        }
        if !is_app_otp && ans.eq_ignore_ascii_case("r") {
            let mut sms_payload = json!({ "access_token": access_token });
            if app_target && !app_key.is_empty() {
                sms_payload["twoFactoryTarget"] = json!("APPLICATION_TWO_FACTORY");
                sms_payload["key"] = json!(app_key);
            }
            let _ = send_with_bag(
                client,
                bag,
                reqwest::Method::POST,
                &format!("{origin}/api/bff/v1.2/2factor/send_sms"),
                &hdrs,
                Some(serde_json::to_vec(&sms_payload).unwrap()),
            )
            .await;
            eprintln!("[scu-litget] 已请求重新发送短信验证码。");
            continue;
        }
        if is_app_otp && has_device && !verify_code.is_empty() && ans.eq_ignore_ascii_case("c") {
            let mut c_url =
                format!("{origin}/api/bff/v1.2/2factor/verify/confirm?verifyCode={verify_code}");
            if app_target && !app_key.is_empty() {
                c_url.push_str(&format!("&purchaseId={app_key}&sp_login=true"));
            }
            if let Ok((_, _, ctxt, _)) =
                send_with_bag(client, bag, reqwest::Method::GET, &c_url, &hdrs, None).await
            {
                if parse_json_obj(&ctxt)
                    .get("data")
                    .and_then(|d| d.get("result"))
                    .and_then(Value::as_str)
                    == Some("ALLOW")
                {
                    return Ok(());
                }
            }
            eprintln!("[scu-litget] 尚未检测到手机端确认通过，请重试。");
            continue;
        }

        let mut otp_body = form_dto.clone();
        otp_body["otpCode"] = json!(ans);
        otp_body["enterpriseId"] = json!(enterprise_id);
        if app_target && !app_key.is_empty() {
            otp_body["purchaseId"] = json!(app_key);
            otp_body["sp_login"] = json!(true);
        }
        let (_, _, otxt, _) = send_with_bag(
            client,
            bag,
            reqwest::Method::POST,
            &format!("{origin}/api/bff/v1.2/2factor/otpcode"),
            &hdrs,
            Some(serde_json::to_vec(&otp_body).unwrap()),
        )
        .await
        .map_err(|e| AppError::service(format!("提交二次验证码失败：{e}")))?;
        let ov = parse_json_obj(&otxt);
        if api_ok(&ov) {
            return Ok(());
        }
        if attempt == 4 {
            return Err(AppError::AuthRequired {
                kind: "scu_auth_required",
                reason: "two_factor_required".to_string(),
                message: format!("多次二次验证未通过：{}", login_error_detail(&ov)),
                hint: Some(auth_hint_for_reason("two_factor_required")),
                retry_after_sec: None,
            });
        }
        eprintln!("[scu-litget] 验证码未通过，请重试。");
    }
    Ok(())
}

/// Direct `id.scu.edu.cn` login with SM2 encryption, optional worker OCR, interactive fallback, and circuit breaker.
pub async fn perform_login(
    paths: &RootPaths,
    config: &AppConfig,
    explicit_username: Option<&str>,
    explicit_password: Option<String>,
    interactive: bool,
    save_on_success: Option<bool>,
) -> Result<Value, AppError> {
    let is_explicit_manual = explicit_password.is_some();
    if !is_explicit_manual {
        let rem = cooldown_remaining_secs(paths);
        if rem > 0 {
            return Err(AppError::AuthRequired {
                kind: "scu_auth_required",
                reason: "cooldown_active".to_string(),
                message: format!(
                    "机构认证处于防锁号冷却保护中（剩余 {rem} 秒），已拒绝自动重试。"
                ),
                hint: Some(auth_hint_for_reason("cooldown_active")),
                retry_after_sec: Some(rem as f64),
            });
        }
    }

    let client = build_scu_http_client(config.network.timeout_sec)?;
    let mut bag = CookieBag::from_state(&load_storage_state(paths));
    let (ext_id, cb_url, raw_login_url) = start_webvpn_cas(&client, &mut bag).await?;
    let cas_url = from_webvpn_url(&raw_login_url);

    let (ticket_opt, page_text, landing_u) =
        match follow_cas_redirects(&client, &mut bag, &cas_url, &cb_url).await {
            Ok(res) => res,
            Err(_) => follow_cas_redirects(&client, &mut bag, &raw_login_url, &cb_url)
                .await
                .map_err(|e| AppError::service(format!("访问统一认证地址失败：{e}")))?,
        };

    if let Some(ticket) = ticket_opt {
        let sites = finish_webvpn_cas(paths, &client, &mut bag, &ext_id, &cb_url, &ticket).await?;
        return Ok(json!({
            "authenticated": true,
            "method": "sso_renew",
            "cached_sites_count": sites,
        }));
    }

    static SP_RE: OnceLock<Regex> = OnceLock::new();
    static AK_RE: OnceLock<Regex> = OnceLock::new();
    let sp_code = SP_RE
        .get_or_init(|| Regex::new(r#"sp_code=([^&"'\s]+)"#).unwrap())
        .captures(&page_text)
        .map(|c| c[1].to_string())
        .unwrap_or_default();
    let app_key = AK_RE
        .get_or_init(|| Regex::new(r#"application_key=([^&"'\s]+)"#).unwrap())
        .captures(&page_text)
        .map(|c| c[1].to_string())
        .unwrap_or_default();

    let origin = format!(
        "{}://{}",
        landing_u.scheme(),
        landing_u.host_str().unwrap_or(SCU_ID_HOST)
    );

    // Resolve credentials
    let (saved_creds, _) = load_credentials(paths, None);
    let (mut user, mut pwd, mut source, mut typed_interactively) =
        if let Some(exp_pwd) = explicit_password {
            let u = explicit_username
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToString::to_string)
                .or_else(|| saved_creds.as_ref().map(|c| c.username.clone()))
                .ok_or_else(|| {
                    AppError::input("使用 `--password-stdin` 登录时须提供 `--username` 或先初始化保存学工号。")
                })?;
            (u, exp_pwd, "stdin", false)
        } else if let Some(c) = saved_creds.as_ref().filter(|c| {
            explicit_username
                .map(|eu| eu.trim().is_empty() || eu.trim() == c.username)
                .unwrap_or(true)
        }) {
            (c.username.clone(), c.password.clone(), c.source, false)
        } else if interactive && is_interactive_tty() {
            eprintln!("\n[scu-litget] 四川大学统一身份认证（密码经 SM2 加密直连提交）。");
            let def_u = explicit_username.unwrap_or("").trim();
            let prompt_u = if def_u.is_empty() {
                "学工号: ".to_string()
            } else {
                format!("学工号 [{def_u}]: ")
            };
            let input_u = prompt_stderr(&prompt_u)?;
            let final_u = if input_u.is_empty() {
                def_u.to_string()
            } else {
                input_u
            };
            if final_u.is_empty() {
                return Err(AppError::AuthRequired {
                    kind: "init_required",
                    reason: "credentials_missing".to_string(),
                    message: "未输入学工号。".to_string(),
                    hint: Some(auth_hint_for_reason("credentials_missing")),
                    retry_after_sec: None,
                });
            }
            let input_p = read_password_from_stdin_or_tty(false, "密码: ")?;
            (final_u, input_p, "prompt", true)
        } else {
            return Err(AppError::AuthRequired {
                kind: "init_required",
                reason: "credentials_missing".to_string(),
                message: "机构凭据未初始化，非交互环境已立即停止并快速失败。".to_string(),
                hint: Some(auth_hint_for_reason("credentials_missing")),
                retry_after_sec: None,
            });
        };

    let api_hdrs = id_api_headers(&origin, None);
    let id_host = Url::parse(&origin)
        .ok()
        .and_then(|u| u.host_str().map(ToString::to_string))
        .unwrap_or_else(|| SCU_ID_HOST.to_string());

    let mut access_token: Option<String> = None;
    for _ in 0..4 {
        let ts = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis().to_string())
            .unwrap_or_else(|_| "0".to_string());

        let mut show_captcha = true;
        if let Ok((200, _, ptxt, _)) = send_with_bag(
            &client,
            &mut bag,
            reqwest::Method::GET,
            &format!(
                "{origin}{PUBLIC_API_PREFIX}/pre_frontend_login?_enterprise_id={SCU_IDAAS_ENTERPRISE_ID}&timestamp={ts}"
            ),
            &api_hdrs,
            None,
        )
        .await
        {
            if let Some(sc) = parse_json_obj(&ptxt)
                .get("data")
                .and_then(|d| d.get("showCaptcha"))
                .and_then(Value::as_bool)
            {
                show_captcha = sc;
            }
        }

        // Strip any pre-login JSESSIONID on id.scu.edu.cn so `session/save` never triggers proxy/SPA 2FA
        bag.clear_host(&id_host);

        // Fetch SM2 key
        let mut sm2_pub = String::new();
        let mut sm2_code = String::new();
        for _ in 0..3 {
            if let Ok((200, _, ktxt, _)) = send_with_bag(
                &client,
                &mut bag,
                reqwest::Method::POST,
                &format!("{origin}{PUBLIC_API_PREFIX}/sm2_key"),
                &api_hdrs,
                Some(b"{}".to_vec()),
            )
            .await
            {
                let kv = parse_json_obj(&ktxt);
                if let Some(kd) = kv.get("data").and_then(Value::as_object) {
                    sm2_pub = kd
                        .get("publicKey")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    sm2_code = kd
                        .get("code")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    if !sm2_pub.is_empty() && !sm2_code.is_empty() {
                        break;
                    }
                }
            }
        }
        if sm2_pub.is_empty() {
            pwd.zeroize();
            return Err(AppError::service("获取统一认证 SM2 公钥失败，请稍后重试。"));
        }

        let enc_pwd = sm2::encrypt_password_b64(&sm2_pub, &pwd)?;
        let mut body_obj = json!({
            "client_id": SCU_IDAAS_CLIENT_ID,
            "grant_type": "password",
            "scope": "read",
            "username": user,
            "password": enc_pwd,
            "_enterprise_id": SCU_IDAAS_ENTERPRISE_ID,
            "sm2_code": sm2_code,
        });

        if show_captcha {
            let (_, _, ctxt, _) = send_with_bag(
                &client,
                &mut bag,
                reqwest::Method::GET,
                &format!(
                    "{origin}{PUBLIC_API_PREFIX}/one_time_login/captcha?_enterprise_id={SCU_IDAAS_ENTERPRISE_ID}&timestamp={ts}"
                ),
                &api_hdrs,
                None,
            )
            .await
            .map_err(|e| AppError::service(format!("获取统一认证验证码失败：{e}")))?;
            let cv = parse_json_obj(&ctxt);
            let cap_b64 = cv
                .get("data")
                .and_then(|d| d.get("captcha"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let cap_code = cv
                .get("data")
                .and_then(|d| d.get("code"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if cap_b64.is_empty() {
                pwd.zeroize();
                return Err(AppError::service("统一认证未返回有效图形验证码数据。"));
            }

            let ocr_text = if config.login.captcha_ocr {
                crate::worker_bridge::solve_captcha_via_worker(paths, cap_b64)
                    .await
                    .unwrap_or_default()
            } else {
                String::new()
            };

            let chosen_cap = if !ocr_text.is_empty() {
                ocr_text
            } else if interactive && is_interactive_tty() {
                if let Ok(png_bytes) = B64.decode(cap_b64) {
                    render_png_ansi_stderr(&png_bytes);
                }
                let typed = prompt_stderr("请输入上方图形验证码（直接回车换一张）: ")?;
                if typed.is_empty() {
                    continue;
                }
                typed
            } else {
                pwd.zeroize();
                record_auth_failure(paths, config, "captcha_required");
                return Err(AppError::AuthRequired {
                    kind: "scu_auth_required",
                    reason: "captcha_required".to_string(),
                    message: "统一身份认证要求图形验证码且本地离线识别未就绪，非交互环境已快速失败。".to_string(),
                    hint: Some(auth_hint_for_reason("captcha_required")),
                    retry_after_sec: None,
                });
            };
            body_obj["cap_code"] = json!(cap_code);
            body_obj["cap_text"] = json!(chosen_cap);
        }

        let raw_req = serde_json::to_vec(&body_obj).unwrap();
        let (status, _, rtxt, _) = send_with_bag(
            &client,
            &mut bag,
            reqwest::Method::POST,
            &format!("{origin}{PUBLIC_API_PREFIX}/rest_token"),
            &api_hdrs,
            Some(raw_req),
        )
        .await
        .map_err(|e| AppError::service(format!("提交统一认证请求失败：{e}")))?;

        let rv = parse_json_obj(&rtxt);
        if api_ok(&rv) {
            if let Some(tok) = rv
                .get("data")
                .and_then(|d| d.get("access_token"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                access_token = Some(tok.to_string());
                break;
            }
        }

        let detail = login_error_detail(&rv);
        if detail == "invalid_captcha" {
            continue;
        }
        if matches!(detail.as_str(), "invalid_password" | "invalid_user" | "user_not_found") {
            record_auth_failure(paths, config, "invalid_credentials");
            if !interactive || !is_interactive_tty() || is_explicit_manual {
                pwd.zeroize();
                return Err(AppError::AuthRequired {
                    kind: "scu_auth_required",
                    reason: "invalid_credentials".to_string(),
                    message: "学工号或密码错误，已启动防锁号冷却保护。".to_string(),
                    hint: Some(auth_hint_for_reason("invalid_credentials")),
                    retry_after_sec: Some(cooldown_remaining_secs(paths) as f64),
                });
            }
            eprintln!("[scu-litget] 学工号或密码错误。");
            let retry_p = prompt_hidden_password_stderr("请重新输入密码（直接回车放弃）: ")
                .unwrap_or_default();
            if retry_p.is_empty() {
                pwd.zeroize();
                return Err(AppError::AuthRequired {
                    kind: "scu_auth_required",
                    reason: "invalid_credentials".to_string(),
                    message: "密码错误，已放弃登录。".to_string(),
                    hint: Some(auth_hint_for_reason("invalid_credentials")),
                    retry_after_sec: None,
                });
            }
            pwd = retry_p;
            source = "prompt";
            typed_interactively = true;
            continue;
        }
        if detail.contains("lock") {
            pwd.zeroize();
            record_auth_failure(paths, config, "account_locked");
            return Err(AppError::AuthRequired {
                kind: "scu_auth_required",
                reason: "account_locked".to_string(),
                message: "账号已被学校统一身份认证锁定。".to_string(),
                hint: Some(auth_hint_for_reason("account_locked")),
                retry_after_sec: Some(cooldown_remaining_secs(paths) as f64),
            });
        }
        pwd.zeroize();
        record_auth_failure(paths, config, "login_rejected");
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "login_rejected".to_string(),
            message: format!("统一身份认证未通过（HTTP {status}）。"),
            hint: Some(auth_hint_for_reason("login_rejected")),
            retry_after_sec: None,
        });
    }

    let Some(token) = access_token else {
        pwd.zeroize();
        record_auth_failure(paths, config, "login_attempts_exhausted");
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "login_attempts_exhausted".to_string(),
            message: "多次验证码或登录尝试未成功，已停止自动重试以保护账号安全。".to_string(),
            hint: Some(auth_hint_for_reason("captcha_required")),
            retry_after_sec: None,
        });
    };

    save_idaas_token(paths, &token);
    let (mut save_ok, _) = save_idaas_session_cookie(&client, &mut bag, &origin, &token).await;

    let mut final_ticket: Option<String> = None;
    if save_ok {
        if let Ok((t, _, _)) = follow_cas_redirects(&client, &mut bag, &cas_url, &cb_url).await {
            final_ticket = t;
        }
    }
    if final_ticket.is_none() && !sp_code.is_empty() && !app_key.is_empty() {
        let sp_url = format!(
            "{origin}/api/bff/v1.2/commons/sp_logged?access_token={}&sp_code={}&application_key={}",
            urlencoding::encode(&token),
            urlencoding::encode(&sp_code),
            urlencoding::encode(&app_key)
        );
        if let Ok((t, _, u)) = follow_cas_redirects(&client, &mut bag, &sp_url, &cb_url).await {
            if t.is_some() {
                final_ticket = t;
            } else if u.fragment().unwrap_or("").to_lowercase().contains("twofactor")
                || u.fragment().unwrap_or("").to_lowercase().contains("second/auth")
            {
                let app_target = u
                    .fragment()
                    .unwrap_or("")
                    .contains("APPLICATION_TWO_FACTORY");
                interactive_two_factor(
                    &client,
                    &mut bag,
                    &origin,
                    &token,
                    SCU_IDAAS_ENTERPRISE_ID,
                    &app_key,
                    app_target,
                )
                .await?;
                let (ok2, _) = save_idaas_session_cookie(&client, &mut bag, &origin, &token).await;
                save_ok = ok2;
                if save_ok {
                    if let Ok((t2, _, _)) =
                        follow_cas_redirects(&client, &mut bag, &cas_url, &cb_url).await
                    {
                        final_ticket = t2;
                    }
                }
            }
        }
    }

    if final_ticket.is_none() && !save_ok {
        interactive_two_factor(
            &client,
            &mut bag,
            &origin,
            &token,
            SCU_IDAAS_ENTERPRISE_ID,
            &app_key,
            false,
        )
        .await?;
        let (ok2, _) = save_idaas_session_cookie(&client, &mut bag, &origin, &token).await;
        if ok2 {
            if let Ok((t2, _, _)) =
                follow_cas_redirects(&client, &mut bag, &cas_url, &cb_url).await
            {
                final_ticket = t2;
            }
        }
    }

    let Some(ticket) = final_ticket else {
        pwd.zeroize();
        record_auth_failure(paths, config, "ticket_missing");
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "two_factor_required".to_string(),
            message: "统一身份认证未签发 CAS 票据（上游可能触发了二次认证）。".to_string(),
            hint: Some(auth_hint_for_reason("two_factor_required")),
            retry_after_sec: None,
        });
    };

    let sites = finish_webvpn_cas(paths, &client, &mut bag, &ext_id, &cb_url, &ticket).await?;

    let should_save = match save_on_success {
        Some(b) => b,
        None => typed_interactively,
    };
    let mut saved_now = false;
    if should_save {
        if save_encrypted_credentials(paths, &user, &pwd, None).is_ok() {
            saved_now = true;
        }
    }
    let masked_u = mask_username(&user);
    user.zeroize();
    pwd.zeroize();

    Ok(json!({
        "authenticated": true,
        "username": masked_u,
        "method": source,
        "credentials_saved": saved_now || matches!(source, "encrypted_store" | "env"),
        "cached_sites_count": sites,
    }))
}

pub async fn ensure_scu_authenticated(
    paths: &RootPaths,
    config: &AppConfig,
    allow_auto_login: bool,
    interactive: bool,
) -> Result<(), AppError> {
    if check_webvpn_session_cached(paths).await {
        return Ok(());
    }
    if http_sso_renew(paths, config).await {
        return Ok(());
    }
    if !allow_auto_login || !config.login.auto {
        return Err(AppError::AuthRequired {
            kind: "scu_auth_required",
            reason: "session_expired".to_string(),
            message: "机构会话已过期且当前禁用了自动登录。".to_string(),
            hint: Some(auth_hint_for_reason("session_expired")),
            retry_after_sec: None,
        });
    }
    perform_login(paths, config, None, None, interactive, None).await?;
    Ok(())
}

pub async fn get_auth_status(
    paths: &RootPaths,
    config: &AppConfig,
    try_renew: bool,
) -> Value {
    let (_, cred_status) = load_credentials(paths, None);
    let has_state = paths.storage_state_path().is_file();
    let has_token = paths.idaas_token_path().is_file();
    let fail = read_failure_state(paths);
    let cooldown = cooldown_remaining_secs(paths);

    let mut alive = has_state && check_webvpn_session_cached(paths).await;
    let mut renewed = false;
    if !alive && try_renew && http_sso_renew(paths, config).await {
        alive = true;
        renewed = true;
    }

    json!({
        "authenticated": alive,
        "renewed": renewed,
        "root_dir": paths.root.display().to_string(),
        "credentials": cred_status.to_json(),
        "has_storage_state": paths.storage_state_path().is_file(),
        "has_idaas_token": has_token,
        "cooldown_remaining_sec": cooldown,
        "consecutive_failures": fail.consecutive_failures,
        "auto_login": config.login.auto,
    })
}

pub fn logout(paths: &RootPaths, forget_credentials: bool) -> Value {
    let _ = fs::remove_file(paths.storage_state_path());
    let _ = fs::remove_file(paths.session_check_path());
    let _ = fs::remove_file(paths.carsi_bound_path());
    clear_idaas_token(paths);
    clear_auth_failure(paths);
    if forget_credentials {
        delete_credentials(paths);
        let _ = fs::remove_file(paths.onboarding_path());
    }
    let (_, cred_status) = load_credentials(paths, None);
    json!({
        "logged_out": true,
        "credentials_forgotten": forget_credentials,
        "credentials": cred_status.to_json(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_webvpn_domain_cookie_preserves_leading_dot_for_playwright() {
        let mut bag = CookieBag::default();
        let req_url = Url::parse("https://webvpn.scu.edu.cn/api/access/auth/finish").unwrap();
        let mut hdrs = reqwest::header::HeaderMap::new();
        hdrs.insert(
            reqwest::header::SET_COOKIE,
            "webvpn-token=test_tok; Domain=scu.edu.cn; Path=/; HttpOnly; Secure"
                .parse()
                .unwrap(),
        );
        bag.ingest_response_cookies(&req_url, &hdrs);
        let state = bag.merge_into_state(StorageState::default());
        assert_eq!(state.cookies.len(), 1);
        assert_eq!(state.cookies[0].domain, ".scu.edu.cn");

        let legacy = StorageState {
            cookies: vec![StoredCookie {
                name: "webvpn-token".into(),
                value: "legacy_tok".into(),
                domain: "scu.edu.cn".into(),
                path: "/".into(),
                expires: -1.0,
                http_only: true,
                secure: true,
                same_site: "Lax".into(),
            }],
            origins: vec![],
        };
        let upgraded = CookieBag::from_state(&legacy).merge_into_state(StorageState::default());
        assert_eq!(upgraded.cookies[0].domain, ".scu.edu.cn");
    }
}
