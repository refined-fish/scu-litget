"""Shared SCU session store (`storage_state.json` + persisted IDaaS token) and HTTP clients."""

from __future__ import annotations

import json
import secrets
import time
from http.cookiejar import Cookie
from typing import Any

import httpx
from filelock import FileLock

from .config import (
    DEFAULT_UA,
    WEBVPN_NAV_CUSTOM_URL,
    WEBVPN_NAV_SITES_URL,
    AppConfig,
    secure_data_file,
)

BROWSER_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_SESSION_CHECK_TIMEOUT_SEC = 3.0
_SESSION_CHECK_TTL_SEC = 45.0


def _read_session_check(config: AppConfig) -> dict[str, Any] | None:
    try:
        data = json.loads(config.session_check_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_session_check(config: AppConfig, *, state_mtime: int, alive: bool) -> None:
    try:
        config.ensure_data_dir()
        tmp = config.session_check_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"state_mtime": state_mtime, "checked_at": time.time(), "alive": alive}),
            encoding="utf-8",
        )
        tmp.replace(config.session_check_path)
    except OSError:
        pass


# --------------------------------------------------------------------------- IDaaS token store


def load_idaas_token(config: AppConfig) -> str | None:
    path = config.idaas_token_path
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            tok = str(data.get("access_token") or "").strip()
            return tok or None
    except (OSError, json.JSONDecodeError):
        pass
    return None


def save_idaas_token(config: AppConfig, token: str) -> None:
    tok = (token or "").strip()
    if not tok:
        return
    config.ensure_data_dir()
    tmp = config.idaas_token_path.with_suffix(".json.tmp")
    try:
        tmp.write_text(
            json.dumps({"access_token": tok, "saved_at": int(time.time())}, ensure_ascii=False),
            encoding="utf-8",
        )
        secure_data_file(tmp)
        tmp.replace(config.idaas_token_path)
        secure_data_file(config.idaas_token_path)
    except OSError:
        pass


def clear_idaas_token(config: AppConfig) -> None:
    try:
        config.idaas_token_path.unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------------- storage_state I/O


def load_storage_state(config: AppConfig) -> dict[str, Any] | None:
    if not config.storage_state_path.is_file():
        return None
    try:
        with FileLock(str(config.storage_lock_path), timeout=10):
            data = json.loads(config.storage_state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_storage_state(config: AppConfig, state: dict[str, Any]) -> None:
    config.ensure_data_dir()
    with FileLock(str(config.storage_lock_path), timeout=10):
        tmp = config.storage_state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        secure_data_file(tmp)
        tmp.replace(config.storage_state_path)
        secure_data_file(config.storage_state_path)
        try:
            config.session_check_path.unlink(missing_ok=True)
        except OSError:
            pass


# --------------------------------------------------------------------------- cookie conversion


def cookies_from_state(state: dict[str, Any] | None) -> httpx.Cookies:
    jar = httpx.Cookies()
    for c in (state or {}).get("cookies") or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        domain = str(c.get("domain") or "")
        if not name or not domain:
            continue
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires < time.time():
            continue
        jar.set(name, str(c.get("value") or ""), domain=domain, path=str(c.get("path") or "/"))
    return jar


def _cookie_to_state(c: Cookie) -> dict[str, Any]:
    http_only = c.has_nonstandard_attr("HttpOnly") or c.has_nonstandard_attr("httponly")
    return {
        "name": c.name,
        "value": c.value or "",
        "domain": c.domain,
        "path": c.path or "/",
        "expires": float(c.expires) if c.expires else -1,
        "httpOnly": http_only,
        "secure": bool(c.secure),
        "sameSite": "Lax",
    }


def merge_cookies_into_state(config: AppConfig, jar: httpx.Cookies) -> dict[str, Any]:
    """Merge an httpx cookie jar back into storage_state (keyed by name/domain/path)."""
    state = load_storage_state(config) or {"cookies": [], "origins": []}
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for c in state.get("cookies") or []:
        if isinstance(c, dict) and c.get("name") and c.get("domain"):
            merged[(str(c["name"]), str(c["domain"]), str(c.get("path") or "/"))] = c
    for c in jar.jar:
        entry = _cookie_to_state(c)
        merged[(entry["name"], entry["domain"], entry["path"])] = entry
    state["cookies"] = list(merged.values())
    state.setdefault("origins", [])
    save_storage_state(config, state)
    return state


# --------------------------------------------------------------------------- clients


def public_client(config: AppConfig, **kwargs: Any) -> httpx.AsyncClient:
    """Plain HTTP client for public metadata resolution APIs (honours system proxy settings)."""
    params: dict[str, Any] = {
        "timeout": config.http_timeout,
        "follow_redirects": True,
        "headers": {"User-Agent": DEFAULT_UA},
    }
    params.update(kwargs)
    return httpx.AsyncClient(**params)


def session_client(
    config: AppConfig,
    *,
    direct: bool = True,
    follow_redirects: bool = True,
    timeout: float | None = None,
) -> httpx.AsyncClient:
    """HTTP client preloaded with the persisted SCU/publisher cookies.

    `direct=True` disables system proxies (`trust_env=False`) so `*.scu.edu.cn` connects directly.
    """
    return httpx.AsyncClient(
        cookies=cookies_from_state(load_storage_state(config)),
        trust_env=not direct,
        follow_redirects=follow_redirects,
        timeout=timeout or config.http_timeout,
        headers=dict(BROWSER_HEADERS),
    )


# --------------------------------------------------------------------------- WebVPN helpers


async def webvpn_session_alive(client: httpx.AsyncClient) -> bool:
    try:
        resp = await client.get(WEBVPN_NAV_CUSTOM_URL, follow_redirects=False, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            return False
        body = resp.json()
        return isinstance(body, dict) and body.get("code") == 0
    except (httpx.HTTPError, ValueError):
        return False


async def check_webvpn_session(config: AppConfig) -> bool:
    """Quickly check the WebVPN session, with a short negative/positive cache."""
    if not config.storage_state_path.is_file():
        return False
    try:
        state_mtime = int(config.storage_state_path.stat().st_mtime_ns)
    except OSError:
        return False

    cached = _read_session_check(config)
    if cached and cached.get("state_mtime") == state_mtime:
        age = time.time() - float(cached.get("checked_at") or 0)
        if 0 <= age <= _SESSION_CHECK_TTL_SEC and isinstance(cached.get("alive"), bool):
            return bool(cached["alive"])

    alive = False
    try:
        async with session_client(config, timeout=min(config.http_timeout, _SESSION_CHECK_TIMEOUT_SEC)) as client:
            alive = await webvpn_session_alive(client)
    except Exception:
        alive = False
    _write_session_check(config, state_mtime=state_mtime, alive=alive)
    return alive


def save_site_list_cache(config: AppConfig, payload: Any) -> int:
    config.ensure_data_dir()
    sites_flat: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        data = payload.get("data") or {}
        groups = data.get("list") if isinstance(data, dict) else None
        if isinstance(groups, list):
            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                grp_name = str(grp.get("name") or "")
                for s in grp.get("sites") or []:
                    if isinstance(s, dict):
                        sites_flat.append(
                            {"group": grp_name, "name": str(s.get("name") or ""), "url": str(s.get("url") or "")}
                        )
    try:
        config.site_list_cache_path.write_text(
            json.dumps({"updated_at": int(time.time()), "sites": sites_flat}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    return len(sites_flat)


def load_site_list_cache(config: AppConfig) -> list[dict[str, Any]]:
    if not config.storage_state_path.is_file() and not config.site_list_cache_path.is_file():
        return []
    if not config.site_list_cache_path.is_file():
        return []
    try:
        data = json.loads(config.site_list_cache_path.read_text(encoding="utf-8"))
        sites = data.get("sites") if isinstance(data, dict) else None
        return [s for s in sites if isinstance(s, dict)] if isinstance(sites, list) else []
    except (OSError, json.JSONDecodeError):
        return []


async def refresh_site_list_cache(config: AppConfig, client: httpx.AsyncClient) -> int:
    try:
        resp = await client.get(WEBVPN_NAV_SITES_URL, headers={"Accept": "application/json"})
        if resp.status_code == 200:
            return save_site_list_cache(config, resp.json())
    except (httpx.HTTPError, ValueError):
        pass
    return len(load_site_list_cache(config))


def get_device_id(config: AppConfig) -> str:
    """Stable random per-installation device identifier (WebVPN expects a 32-hex visitor id)."""
    config.ensure_data_dir()
    path = config.device_id_path
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) == 32:
            return existing
    except OSError:
        pass
    new_id = secrets.token_hex(16)
    try:
        path.write_text(new_id, encoding="utf-8")
    except OSError:
        pass
    return new_id
