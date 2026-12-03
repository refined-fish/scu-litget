"""Configuration, paths, timeouts, and environment loading for scu_lit."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)

WEBVPN_HOST = "webvpn.scu.edu.cn"
WEBVPN_BASE = f"https://{WEBVPN_HOST}"
WEBVPN_LOGIN_URL = f"{WEBVPN_BASE}/auth/login"
WEBVPN_AUTH_START_URL = f"{WEBVPN_BASE}/api/access/auth/start"
WEBVPN_AUTH_LIST_URL = f"{WEBVPN_BASE}/api/access/authentication/list"
WEBVPN_NAV_CUSTOM_URL = f"{WEBVPN_BASE}/api/access/nav/custom"
WEBVPN_NAV_SITES_URL = f"{WEBVPN_BASE}/api/access/nav/site-list"
WEBVPN_CAS_EXTERNAL_ID = "fNr3T4h3"

SCU_ID_HOST = "id.scu.edu.cn"
CARSI_DS_URL = "https://ds.carsi.edu.cn/ds/index.html"


def _load_dotenv_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_dotenv() -> None:
    """Load optional .env from CWD or package workspace root without overriding env."""
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[2] / ".env",
    ]
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            _load_dotenv_file(resolved)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return default


@dataclass(slots=True)
class AppConfig:
    data_dir: Path
    browser_profile_dir: Path
    storage_state_path: Path
    storage_lock_path: Path
    login_lock_path: Path
    site_list_cache_path: Path
    acl_cache_path: Path
    default_output_dir: Path
    http_timeout: float
    browser_timeout: float
    login_timeout: float
    unpaywall_email: str
    openalex_api_key: str
    ncbi_api_key: str
    auto_login: bool = True

    @classmethod
    def load(cls, output_dir_override: str | Path | None = None) -> AppConfig:
        load_dotenv()

        custom_data = _env_str("LITGET_DATA_DIR")
        if custom_data:
            data_dir = Path(custom_data).expanduser()
        else:
            local_app_data = _env_str("LOCALAPPDATA")
            if local_app_data:
                data_dir = Path(local_app_data) / "scu-lit"
            else:
                data_dir = Path.home() / ".local" / "share" / "scu-lit"

        if output_dir_override is not None and str(output_dir_override).strip():
            out_dir = Path(output_dir_override).expanduser()
        else:
            out_dir = Path(_env_str("LITGET_OUTPUT_DIR", "./downloads")).expanduser()

        storage_state_path = data_dir / "storage_state.json"
        return cls(
            data_dir=data_dir,
            browser_profile_dir=data_dir / "browser-profile",
            storage_state_path=storage_state_path,
            storage_lock_path=data_dir / "storage_state.json.lock",
            login_lock_path=data_dir / "auth_login.lock",
            site_list_cache_path=data_dir / "site_list_cache.json",
            acl_cache_path=data_dir / "acl_cache.json",
            default_output_dir=out_dir,
            http_timeout=_env_float("LITGET_HTTP_TIMEOUT", 25.0),
            browser_timeout=_env_float("LITGET_BROWSER_TIMEOUT", 45.0),
            login_timeout=_env_float("LITGET_LOGIN_TIMEOUT", 300.0),
            unpaywall_email=_env_str("UNPAYWALL_EMAIL") or _env_str("PAPER_SEARCH_MCP_UNPAYWALL_EMAIL"),
            openalex_api_key=_env_str("OPENALEX_API_KEY") or _env_str("PAPER_SEARCH_MCP_OPENALEX_API_KEY"),
            ncbi_api_key=_env_str("NCBI_API_KEY"),
            auto_login=_env_bool("LITGET_AUTO_LOGIN", True),
        )

    def ensure_data_dir(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.browser_profile_dir.mkdir(parents=True, exist_ok=True)
