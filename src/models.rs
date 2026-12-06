use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub const ENGINE_BROWSER_ID: &str = "chromium-146 (engine/0.6.5)";
pub const DEFAULT_CHROME_UA_WIN: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36";
pub const DEFAULT_CHROME_UA_LINUX: &str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36";

pub fn default_browser_ua() -> &'static str {
    if cfg!(target_os = "windows") {
        DEFAULT_CHROME_UA_WIN
    } else {
        DEFAULT_CHROME_UA_LINUX
    }
}

#[derive(Debug, Clone)]
pub struct FetchDiag {
    pub url: String,
    pub stage: String,
    pub challenge_type: Option<String>,
    pub http_status: Option<u16>,
    pub scu_channel: Option<String>,
    pub browser: String,
}

impl Default for FetchDiag {
    fn default() -> Self {
        Self {
            url: String::new(),
            stage: "fetch".to_string(),
            challenge_type: None,
            http_status: None,
            scu_channel: None,
            browser: ENGINE_BROWSER_ID.to_string(),
        }
    }
}

impl FetchDiag {
    pub fn to_json(&self) -> Value {
        json!({
            "url": self.url,
            "stage": self.stage,
            "challenge_type": self.challenge_type,
            "http_status": self.http_status,
            "scu_channel": self.scu_channel,
            "browser": self.browser,
        })
    }
}

#[derive(Debug)]
pub enum AppError {
    Input {
        message: String,
        hint: Option<String>,
    },
    AuthRequired {
        kind: &'static str, // "scu_auth_required" | "init_required"
        reason: String,
        message: String,
        hint: Option<String>,
        retry_after_sec: Option<f64>,
    },
    VerificationRequired {
        message: String,
        hint: Option<String>,
        diag: FetchDiag,
    },
    Environment {
        kind: &'static str, // "environment_unavailable" | "browser_busy" | "runtime_busy" | "gui_unavailable"
        message: String,
        hint: Option<String>,
        details: Option<Value>,
    },
    Service {
        message: String,
        hint: Option<String>,
        diag: Option<FetchDiag>,
    },
    Config {
        message: String,
        hint: Option<String>,
    },
}

impl AppError {
    pub fn input(msg: impl Into<String>) -> Self {
        Self::Input {
            message: msg.into(),
            hint: None,
        }
    }

    pub fn input_with_hint(msg: impl Into<String>, hint: impl Into<String>) -> Self {
        Self::Input {
            message: msg.into(),
            hint: Some(hint.into()),
        }
    }

    pub fn config(msg: impl Into<String>) -> Self {
        Self::Config {
            message: msg.into(),
            hint: None,
        }
    }

    pub fn service(msg: impl Into<String>) -> Self {
        Self::Service {
            message: msg.into(),
            hint: None,
            diag: None,
        }
    }

    pub fn exit_code(&self) -> i32 {
        match self {
            Self::Input { .. } => 1,
            Self::AuthRequired { .. } => 2,
            Self::VerificationRequired { .. } => 3,
            Self::Environment { .. } => 4,
            Self::Service { .. } => 5,
            Self::Config { .. } => 6,
        }
    }

    pub fn to_envelope(&self) -> Value {
        match self {
            Self::Input { message, hint } => make_error("input", message, hint.as_deref(), None),
            Self::AuthRequired {
                kind,
                reason,
                message,
                hint,
                retry_after_sec,
            } => {
                let mut details = json!({ "reason": reason });
                if let Some(sec) = retry_after_sec {
                    details["retry_after_sec"] = json!((sec * 10.0).round() / 10.0);
                }
                make_error(kind, message, hint.as_deref(), Some(details))
            }
            Self::VerificationRequired {
                message,
                hint,
                diag,
            } => make_error(
                "human_verification_required",
                message,
                hint.as_deref(),
                Some(diag.to_json()),
            ),
            Self::Environment {
                kind,
                message,
                hint,
                details,
            } => make_error(kind, message, hint.as_deref(), details.clone()),
            Self::Service {
                message,
                hint,
                diag,
            } => make_error(
                "service",
                message,
                hint.as_deref(),
                diag.as_ref().map(FetchDiag::to_json),
            ),
            Self::Config { message, hint } => make_error("config", message, hint.as_deref(), None),
        }
    }
}

pub fn make_ok(data: Value, meta: Option<Value>) -> Value {
    let mut out = json!({
        "ok": true,
        "data": data,
    });
    if let Some(m) = meta {
        out["meta"] = m;
    }
    out
}

pub fn make_error(
    kind: &str,
    message: &str,
    hint: Option<&str>,
    details: Option<Value>,
) -> Value {
    let mut err = json!({
        "kind": kind,
        "message": message,
    });
    if let Some(h) = hint {
        if !h.is_empty() {
            err["hint"] = json!(h);
        }
    }
    if let Some(d) = details {
        err["details"] = d;
    }
    json!({
        "ok": false,
        "error": err,
    })
}

pub fn mask_username(raw: &str) -> String {
    let s = raw.trim();
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    if n == 0 {
        return String::new();
    }
    if n >= 8 {
        let head: String = chars[..4].iter().collect();
        let tail: String = chars[n - 4..].iter().collect();
        format!("{head}****{tail}")
    } else if n >= 5 {
        let head: String = chars[..2].iter().collect();
        let tail: String = chars[n - 2..].iter().collect();
        format!("{head}***{tail}")
    } else if n >= 3 {
        let head = chars[0];
        let tail = chars[n - 1];
        let stars = "*".repeat(n - 2);
        format!("{head}{stars}{tail}")
    } else {
        "*".repeat(n)
    }
}

pub fn mask_phone(raw: &str) -> String {
    let s = raw.trim();
    if s.is_empty() || s.contains('*') {
        return s.to_string();
    }
    let chars: Vec<char> = s.chars().collect();
    if chars.len() >= 7 {
        let head: String = chars[..3].iter().collect();
        let tail: String = chars[chars.len() - 4..].iter().collect();
        format!("{head}****{tail}")
    } else {
        mask_username(s)
    }
}

/// Redact any accidental secret or sensitive token substrings from outgoing strings/JSON.
pub fn redact_text(input: &str, extra_secrets: &[String]) -> String {
    let mut out = input.to_string();
    for sec in extra_secrets {
        if sec.len() >= 3 && out.contains(sec) {
            out = out.replace(sec, "***");
        }
    }
    // Redact common query/header tokens if ever embedded in error URLs or messages
    static TOKEN_RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let re = TOKEN_RE.get_or_init(|| {
        regex::Regex::new(
            r#"(?i)((?:access_token|ticket|sp_code|IDP_SEC_TOKEN|Authorization)\s*[=:]\s*(?:Bearer\s+)?)([^\s&'"`,;)]+)"#,
        )
        .expect("valid regex")
    });
    re.replace_all(&out, "${1}***").into_owned()
}

pub fn redact_json_value(val: &mut Value, extra_secrets: &[String]) {
    match val {
        Value::String(s) => {
            *s = redact_text(s, extra_secrets);
        }
        Value::Array(arr) => {
            for item in arr {
                redact_json_value(item, extra_secrets);
            }
        }
        Value::Object(map) => {
            for (_, v) in map.iter_mut() {
                redact_json_value(v, extra_secrets);
            }
        }
        _ => {}
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ParsedIdentifier {
    pub kind: String,
    pub raw: String,
    pub value: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub doi: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pmid: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pmcid: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pii: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    pub slug: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct PaperMetadata {
    pub title: String,
    pub authors: Vec<String>,
    pub journal: String,
    pub year: Option<i32>,
    pub doi: Option<String>,
    pub pmid: Option<String>,
    pub pmcid: Option<String>,
    pub pii: Option<String>,
    pub openalex_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub is_open_access: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub oa_status: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub oa_url: Option<String>,
    pub abstract_text: String,
    pub landing_url: Option<String>,
    pub candidate_urls: Vec<String>,
    pub publisher_domain: Option<String>,
    pub sources: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct AccessPlan {
    pub scu_channel: String, // "webvpn" | "carsi"
    pub webvpn_supported: bool,
    pub webvpn_target_url: Option<String>,
    pub carsi_sso_url: Option<String>,
    pub carsi_login_url: String,
    pub publisher_domain: Option<String>,
    pub note: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct AssetItem {
    pub id: String,
    pub kind: String, // "pdf" | "figure" | "supplement" | "table" | "pdf_embedded_image"
    pub name: String,
    pub label: String,
    #[serde(default)]
    pub caption: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub local_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mime_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub size_bytes: Option<u64>,
    #[serde(default)]
    pub source: String,
}
