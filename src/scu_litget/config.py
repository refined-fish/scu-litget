"""Configuration, paths, and persisted account credentials for scu_litget.

Uses a single JSON config file in the user config directory (`config.json`) containing the SCU
username/password (explicitly accepted risk), browser/network settings, and login options. Session
cookies, persisted IDaaS token, browser profile, CloakBrowser kernel and logs live in `data_dir`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

def _default_browser_ua() -> str:
    """Match CloakBrowser 0.6.5 (Chromium 146) reduced UA so SCU IDaaS tokens never trigger code 827."""
    if sys.platform == "win32":
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/146.0.0.0 Safari/537.36"
        )
    if sys.platform == "darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/146.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/146.0.0.0 Safari/537.36"
    )


DEFAULT_UA = _default_browser_ua()

WEBVPN_HOST = "webvpn.scu.edu.cn"
WEBVPN_BASE = f"https://{WEBVPN_HOST}"
WEBVPN_LOGIN_URL = f"{WEBVPN_BASE}/auth/login"
WEBVPN_AUTH_START_URL = f"{WEBVPN_BASE}/api/access/auth/start"
WEBVPN_AUTH_LIST_URL = f"{WEBVPN_BASE}/api/access/authentication/list"
WEBVPN_NAV_CUSTOM_URL = f"{WEBVPN_BASE}/api/access/nav/custom"
WEBVPN_NAV_SITES_URL = f"{WEBVPN_BASE}/api/access/nav/site-list"
WEBVPN_AUTH_FINISH_URL = f"{WEBVPN_BASE}/api/access/auth/finish"
WEBVPN_USER_INFO_URL = f"{WEBVPN_BASE}/api/access/user/info"
WEBVPN_CAS_EXTERNAL_ID = "fNr3T4h3"
WEBVPN_CAS_CALLBACK_URL = f"{WEBVPN_BASE}/callback/cas/{{external_id}}"

SCU_ID_HOST = "id.scu.edu.cn"
SCU_ID_BASE = f"https://{SCU_ID_HOST}"
SCU_IDAAS_ENTERPRISE_ID = "scdx"
SCU_IDAAS_CLIENT_ID = "1371cbeda563697537f28d99b4744a973uDKtgYqL5B"
SCU_SHIB_IDP_HOST = "idp.scu.edu.cn"
SCU_CARSI_ENTITY_ID = f"https://{SCU_SHIB_IDP_HOST}/idp/shibboleth"
CARSI_DS_URL = "https://ds.carsi.edu.cn/ds/index.html"

APP_DIR_NAME = "scu-litget"
LEGACY_DIR_NAME = "scu-lit"
CONFIG_VERSION = 1


class ConfigError(ValueError):
    """The config file is malformed or cannot be written."""


def mask_username(username: str) -> str:
    """Mask a SCU account for JSON/log output, e.g. 2026****5056."""
    value = (username or "").strip()
    if not value:
        return ""
    if len(value) >= 8:
        return f"{value[:4]}****{value[-4:]}"
    if len(value) >= 5:
        return f"{value[:2]}***{value[-2:]}"
    if len(value) >= 3:
        return f"{value[0]}{'*' * (len(value) - 2)}{value[-1]}"
    return "*" * len(value)


@dataclass(slots=True)
class Credentials:
    username: str
    password: str
    source: str  # config | env


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return default


def _migrate_legacy_dir(parent: Path) -> Path:
    """Losslessly migrate legacy `scu-lit` user directory to `scu-litget` on first run."""
    target = parent / APP_DIR_NAME
    legacy = parent / LEGACY_DIR_NAME
    if not target.exists() and legacy.is_dir():
        try:
            legacy.rename(target)
        except OSError:
            return legacy
    return target


def default_config_dir() -> Path:
    custom = _env_first("SCU_LITGET_CONFIG_DIR", "LITGET_CONFIG_DIR")
    if custom:
        return Path(custom).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA", "").strip()
        parent = Path(base) if base else (Path.home() / "AppData" / "Roaming")
        return _migrate_legacy_dir(parent)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    parent = Path(xdg) if xdg else (Path.home() / ".config")
    return _migrate_legacy_dir(parent)


def default_data_dir() -> Path:
    custom = _env_first("SCU_LITGET_DATA_DIR", "LITGET_DATA_DIR")
    if custom:
        return Path(custom).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        parent = Path(base) if base else (Path.home() / "AppData" / "Local")
        return _migrate_legacy_dir(parent)
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    parent = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return _migrate_legacy_dir(parent)


def _secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            path.chmod(0o700)
        except OSError:
            pass


def _secure_file(path: Path) -> None:
    if os.name != "nt":
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return
    user = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    if not user:
        return
    principal = f"{domain}\\{user}" if domain else user
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:F"],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def secure_data_file(path: Path) -> None:
    """Apply restrictive user-only permissions to session/token/cache files."""
    _secure_file(path)


def _env_float(*names: str, default: float) -> float:
    raw = _env_first(*names)
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _env_nonneg_float(*names: str, default: float) -> float:
    raw = _env_first(*names)
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value >= 0 else default
    except ValueError:
        return default


@dataclass(slots=True)
class AppConfig:
    config_dir: Path = field(default_factory=default_config_dir)
    data_dir: Path = field(default_factory=default_data_dir)
    default_output_dir: Path = field(default_factory=lambda: Path("./downloads"))
    http_timeout: float = 25.0
    browser_timeout: float = 45.0
    login_timeout: float = 300.0
    auto_login: bool = True
    captcha_ocr: bool = True
    auth_failure_cooldown: float = 300.0
    browser_headless: bool = True
    challenge_wait_sec: float = 30.0
    username: str = ""
    password: str = ""
    credential_source: str = "none"
    config_error: str = ""

    @property
    def config_path(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def browser_profile_dir(self) -> Path:
        return self.data_dir / "browser-profile"

    @property
    def browser_cache_dir(self) -> Path:
        return self.data_dir / "browser" / "cloakbrowser"

    @property
    def storage_state_path(self) -> Path:
        return self.data_dir / "storage_state.json"

    @property
    def idaas_token_path(self) -> Path:
        return self.data_dir / "idaas_token.json"

    @property
    def storage_lock_path(self) -> Path:
        return self.data_dir / "storage_state.json.lock"

    @property
    def login_lock_path(self) -> Path:
        return self.data_dir / "auth_login.lock"

    @property
    def site_list_cache_path(self) -> Path:
        return self.data_dir / "site_list_cache.json"

    @property
    def session_check_path(self) -> Path:
        return self.data_dir / "session_check.json"

    @property
    def acl_cache_path(self) -> Path:
        return self.data_dir / "acl_cache.json"

    @property
    def carsi_state_path(self) -> Path:
        return self.data_dir / "carsi_bound.json"

    @property
    def device_id_path(self) -> Path:
        return self.data_dir / "device_id"

    @property
    def installation_path(self) -> Path:
        return self.data_dir / "installation.json"

    @property
    def onboarding_path(self) -> Path:
        return self.data_dir / "onboarding.json"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @classmethod
    def load(cls, output_dir_override: str | Path | None = None) -> AppConfig:
        config_dir = default_config_dir()
        data_dir = default_data_dir()
        raw: dict[str, Any] = {}
        error = ""
        path = config_dir / "config.json"
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                raw = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError) as exc:
                error = f"无法读取配置文件 {path}: {exc}"
                raw = {}

        browser = raw.get("browser") if isinstance(raw.get("browser"), dict) else {}
        network = raw.get("network") if isinstance(raw.get("network"), dict) else {}
        login = raw.get("login") if isinstance(raw.get("login"), dict) else {}
        account = raw.get("account") if isinstance(raw.get("account"), dict) else {}

        env_user = _env_first("SCU_LITGET_USERNAME", "LITGET_SCU_USERNAME")
        env_pass = ""
        if env_user:
            env_pass = os.environ.get("SCU_LITGET_PASSWORD") or os.environ.get("LITGET_SCU_PASSWORD") or ""
        if env_user and env_pass:
            username, password, source = env_user, env_pass, "env"
        else:
            username = str(account.get("username") or "").strip()
            password = str(account.get("password") or "")
            source = "config" if username and password else "none"

        out_dir = (
            Path(output_dir_override).expanduser()
            if output_dir_override is not None and str(output_dir_override).strip()
            else Path(_env_first("SCU_LITGET_OUTPUT_DIR", "LITGET_OUTPUT_DIR", default="./downloads")).expanduser()
        )
        timeout = network.get("timeout_sec")
        try:
            http_timeout = float(timeout) if timeout is not None else 25.0
        except (TypeError, ValueError):
            http_timeout = 25.0
        try:
            challenge_wait = float(browser.get("challenge_wait_sec", 30.0))
        except (TypeError, ValueError):
            challenge_wait = 30.0
        headless = browser.get("headless", True)
        auto_login = login.get("auto", True)
        captcha_ocr = login.get("captcha_ocr", True)

        return cls(
            config_dir=config_dir,
            data_dir=data_dir,
            default_output_dir=out_dir,
            http_timeout=_env_float("SCU_LITGET_HTTP_TIMEOUT", "LITGET_HTTP_TIMEOUT", default=http_timeout),
            browser_timeout=_env_float("SCU_LITGET_BROWSER_TIMEOUT", "LITGET_BROWSER_TIMEOUT", default=45.0),
            login_timeout=_env_float("SCU_LITGET_LOGIN_TIMEOUT", "LITGET_LOGIN_TIMEOUT", default=300.0),
            auto_login=auto_login if isinstance(auto_login, bool) else True,
            captcha_ocr=captcha_ocr if isinstance(captcha_ocr, bool) else True,
            auth_failure_cooldown=_env_nonneg_float(
                "SCU_LITGET_AUTH_FAILURE_COOLDOWN", "LITGET_AUTH_FAILURE_COOLDOWN", default=300.0
            ),
            browser_headless=headless if isinstance(headless, bool) else True,
            challenge_wait_sec=max(0.0, challenge_wait),
            username=username,
            password=password,
            credential_source=source,
            config_error=error,
        )

    def _payload(self) -> dict[str, Any]:
        return {
            "version": CONFIG_VERSION,
            "account": {"username": self.username, "password": self.password},
            "browser": {
                "headless": self.browser_headless,
                "challenge_wait_sec": self.challenge_wait_sec,
            },
            "network": {"timeout_sec": self.http_timeout},
            "login": {"auto": self.auto_login, "captcha_ocr": self.captcha_ocr},
        }

    def save(self) -> None:
        """Atomically persist the current config with restrictive permissions."""
        _secure_dir(self.config_dir)
        tmp = self.config_path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self._payload(), ensure_ascii=False, indent=2), encoding="utf-8")
            _secure_file(tmp)
            tmp.replace(self.config_path)
            _secure_file(self.config_path)
        except OSError as exc:
            raise ConfigError(f"无法写入配置文件 {self.config_path}: {exc}") from exc
        self.config_error = ""

    def ensure_data_dir(self) -> None:
        _secure_dir(self.data_dir)

    def ensure_config_dir(self) -> None:
        _secure_dir(self.config_dir)

    def credentials(self) -> Credentials | None:
        if self.username and self.password:
            return Credentials(self.username, self.password, self.credential_source or "config")
        return None

    def save_credentials(self, username: str, password: str) -> bool:
        username = (username or "").strip()
        if not username or not password:
            return False
        self.username, self.password, self.credential_source = username, password, "config"
        try:
            self.save()
        except ConfigError:
            return False
        return True

    def delete_credentials(self) -> bool:
        had = bool(self.username or self.password)
        self.username, self.password, self.credential_source = "", "", "none"
        try:
            self.save()
        except ConfigError:
            return False
        return had

    def credential_status(self) -> dict[str, Any]:
        return {
            "saved": bool(self.username and self.password),
            "source": self.credential_source if self.username and self.password else None,
            "username": mask_username(self.username) if self.username and self.password else None,
            "config_path": str(self.config_path),
            "config_error": self.config_error or None,
        }

    def public_dict(self) -> dict[str, Any]:
        """Doctor-safe view: never includes the password."""
        return {
            "config_path": str(self.config_path),
            "data_dir": str(self.data_dir),
            "account": {
                "username": mask_username(self.username) if self.username else None,
                "saved": bool(self.username and self.password),
                "source": self.credential_source if self.username and self.password else None,
            },
            "browser": {
                "headless": self.browser_headless,
                "challenge_wait_sec": self.challenge_wait_sec,
                "cache_dir": str(self.browser_cache_dir),
            },
            "network": {"timeout_sec": self.http_timeout},
            "login": {"auto": self.auto_login, "captcha_ocr": self.captcha_ocr},
            "config_error": self.config_error or None,
        }


def saved_username(config: AppConfig) -> str:
    return (config.username or "").strip()
