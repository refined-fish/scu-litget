"""SCU browser-backed authentication, storage_state concurrency locking, and compliant anti-bot detection."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import shutil
import sys
import time
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar
from urllib.parse import urlparse

from filelock import FileLock
import httpx
from playwright.async_api import BrowserContext, Page, async_playwright

from .config import (
    DEFAULT_UA,
    SCU_ID_HOST,
    WEBVPN_BASE,
    WEBVPN_HOST,
    WEBVPN_LOGIN_URL,
    WEBVPN_NAV_CUSTOM_URL,
    WEBVPN_NAV_SITES_URL,
    AppConfig,
)

_BROWSER_CANDIDATES: list[tuple[str, list[Path]]] = [
    (
        "msedge",
        [
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ],
    ),
    (
        "chrome",
        [
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ],
    ),
]

T = TypeVar("T")


class BrowserUnavailableError(RuntimeError):
    """Raised when no supported local Edge/Chrome browser is found."""


class ScuAuthRequiredError(RuntimeError):
    """Raised when SCU institutional session is missing or expired."""


class HumanVerificationRequiredError(RuntimeError):
    """Raised when a target site presents a CAPTCHA or anti-bot challenge."""

    def __init__(self, message: str, *, url: str = "", reason: str = "") -> None:
        super().__init__(message)
        self.url = url
        self.reason = reason


def detect_browser_channel() -> str:
    """Detect locally installed Edge or Chrome without downloading Playwright binaries."""
    for channel, paths in _BROWSER_CANDIDATES:
        for path in paths:
            if path.is_file():
                return channel
    # Also check PATH via shutil.which on Linux/macOS/custom installs
    for channel, exe in [("msedge", "msedge"), ("chrome", "google-chrome"), ("chrome", "chrome")]:
        if shutil.which(exe):
            return channel
    raise BrowserUnavailableError(
        "Neither Microsoft Edge nor Google Chrome was found on this machine. "
        "Please install Edge or Chrome so Playwright can reuse it."
    )


def classify_gate_signals(url: str, title: str, html_text: str) -> dict[str, str] | None:
    """Pure classifier for anti-bot challenges, CAPTCHAs, and SCU login redirects.

    IMPORTANT: This function ONLY detects gates so automation can halt cleanly and defer
    to a human in a visible browser window. Never attempt to bypass or solve challenges.
    """
    low_url = (url or "").lower()
    low_title = (title or "").lower()
    low_html = (html_text or "")[:30000].lower()

    # 1. Anti-bot / CAPTCHA / Proof-of-Work challenges (highest priority)
    cf_markers = (
        "just a moment...",
        "attention required! | cloudflare",
        "/cdn-cgi/challenge-platform/",
        "cf-turnstile",
        "cf_chl_opt",
        "checking your browser before accessing",
        "::cloudflare_error_",
        "there was a problem providing the content you requested",
    )
    for marker in cf_markers:
        if marker in low_title or marker in low_html or marker in low_url:
            return {
                "kind": "human_verification_required",
                "reason": "cloudflare_challenge",
                "message": "Target site presented a Cloudflare/Turnstile human verification challenge.",
            }

    captcha_markers = (
        "g-recaptcha",
        "recaptcha/api.js",
        "h-captcha",
        "hcaptcha.com/1/api.js",
        "verify you are human",
        "are you a robot",
        "complete the security check",
        "altcha",
        "geetest",
    )
    for marker in captcha_markers:
        if marker in low_title or marker in low_html:
            return {
                "kind": "human_verification_required",
                "reason": "captcha_challenge",
                "message": "Target site presented a CAPTCHA/human verification challenge.",
            }

    # 2. SCU WebVPN / IDaaS authentication redirects
    parsed_host = (urlparse(url).hostname or "").lower()
    if parsed_host == WEBVPN_HOST and any(p in low_url for p in ("/auth/", "/login", "?returnurl=")):
        return {
            "kind": "scu_auth_required",
            "reason": "webvpn_login_redirect",
            "message": "SCU WebVPN session is missing or expired.",
        }
    if parsed_host == SCU_ID_HOST or "https-id-scu-edu-cn" in parsed_host:
        if "/login" in low_url or "one_time_login" in low_html:
            return {
                "kind": "scu_auth_required",
                "reason": "scu_idaas_login_redirect",
                "message": "SCU unified identity authentication (id.scu.edu.cn) is required.",
            }

    return None


async def detect_challenge_gate(page: Page) -> dict[str, str] | None:
    """Inspect current Playwright page for any anti-bot challenge or SCU login gate."""
    url = page.url or ""
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        html_text = await page.content()
    except Exception:
        html_text = ""
    return classify_gate_signals(url, title, html_text)


def load_storage_state_dict(config: AppConfig) -> dict[str, Any] | None:
    if not config.storage_state_path.is_file():
        return None
    try:
        with FileLock(str(config.storage_lock_path), timeout=10):
            data = json.loads(config.storage_state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_storage_state_from_dict(config: AppConfig, state: dict[str, Any]) -> None:
    config.ensure_data_dir()
    with FileLock(str(config.storage_lock_path), timeout=10):
        config.storage_state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


async def export_context_storage_state(context: BrowserContext, config: AppConfig) -> None:
    config.ensure_data_dir()
    state = await context.storage_state()
    save_storage_state_from_dict(config, state)


def _save_site_list_cache(config: AppConfig, payload: Any) -> int:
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
                            {
                                "group": grp_name,
                                "name": str(s.get("name") or ""),
                                "url": str(s.get("url") or ""),
                            }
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
    if not config.site_list_cache_path.is_file():
        return []
    try:
        data = json.loads(config.site_list_cache_path.read_text(encoding="utf-8"))
        sites = data.get("sites") if isinstance(data, dict) else None
        return [s for s in sites if isinstance(s, dict)] if isinstance(sites, list) else []
    except (OSError, json.JSONDecodeError):
        return []


async def _check_webvpn_session_via_httpx(config: AppConfig) -> bool:
    state = load_storage_state_dict(config)
    if not state:
        return False

    jar = httpx.Cookies()
    for c in state.get("cookies") or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        domain = str(c.get("domain") or "")
        path = str(c.get("path") or "/")
        if name and domain:
            jar.set(name, val, domain=domain, path=path)

    try:
        async with httpx.AsyncClient(
            cookies=jar,
            trust_env=False,
            follow_redirects=False,
            timeout=min(config.http_timeout, 10.0),
            headers={"User-Agent": DEFAULT_UA},
        ) as client:
            resp = await client.get(WEBVPN_NAV_CUSTOM_URL)
            if resp.status_code != 200:
                return False
            body = resp.json()
            return isinstance(body, dict) and body.get("code") == 0
    except (httpx.HTTPError, ValueError):
        return False


async def auth_status(config: AppConfig, *, try_silent_renew: bool = False) -> dict[str, Any]:
    """Check whether SCU WebVPN / unified auth cookies are present and valid."""
    has_state = config.storage_state_path.is_file()
    has_profile = config.browser_profile_dir.is_dir()
    sites_cached = len(load_site_list_cache(config))

    if not has_state:
        return {
            "authenticated": False,
            "has_storage_state": False,
            "has_browser_profile": has_profile,
            "data_dir": str(config.data_dir),
            "cached_sites_count": sites_cached,
            "reason": "storage_state_missing",
        }

    alive = await _check_webvpn_session_via_httpx(config)
    if alive:
        return {
            "authenticated": True,
            "has_storage_state": True,
            "has_browser_profile": has_profile,
            "data_dir": str(config.data_dir),
            "cached_sites_count": sites_cached,
            "renewed": False,
        }

    if not try_silent_renew:
        return {
            "authenticated": False,
            "has_storage_state": True,
            "has_browser_profile": has_profile,
            "data_dir": str(config.data_dir),
            "cached_sites_count": sites_cached,
            "reason": "session_expired",
        }

    # Try silent SSO renewal in headless browser if CAS/IDaaS cookie survived
    renewed = False
    try:
        async with open_browser_context(config, headed=False, require_auth=False) as (_, context, page):
            await page.goto(WEBVPN_LOGIN_URL, wait_until="domcontentloaded", timeout=int(config.browser_timeout * 1000))
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if "/site-nav" in (page.url or ""):
                    resp = await context.request.get(WEBVPN_NAV_CUSTOM_URL)
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, dict) and data.get("code") == 0:
                            sites_resp = await context.request.get(WEBVPN_NAV_SITES_URL)
                            if sites_resp.status == 200:
                                sites_cached = _save_site_list_cache(config, await sites_resp.json())
                            await export_context_storage_state(context, config)
                            renewed = True
                            break
                await asyncio.sleep(0.5)
    except Exception:
        renewed = False

    return {
        "authenticated": renewed,
        "has_storage_state": config.storage_state_path.is_file(),
        "has_browser_profile": has_profile,
        "data_dir": str(config.data_dir),
        "cached_sites_count": sites_cached,
        "renewed": renewed,
        **({} if renewed else {"reason": "session_expired"}),
    }


async def auth_login(
    config: AppConfig,
    timeout_sec: float | None = None,
    *,
    skip_if_authenticated: bool = False,
    reason_hint: str | None = None,
) -> dict[str, Any]:
    """Launch a visible local Edge/Chrome persistent browser for interactive SCU login.

    Never stores passwords and never automates CAPTCHA solving.
    """
    config.ensure_data_dir()
    channel = detect_browser_channel()
    effective_timeout = timeout_sec or config.login_timeout

    lock = FileLock(str(config.login_lock_path), timeout=effective_timeout)
    await asyncio.to_thread(lock.acquire)
    try:
        if skip_if_authenticated and await _check_webvpn_session_via_httpx(config):
            return {
                "authenticated": True,
                "reused_session": True,
                "browser_channel": channel,
                "storage_state_path": str(config.storage_state_path),
                "browser_profile_dir": str(config.browser_profile_dir),
                "cached_sites_count": len(load_site_list_cache(config)),
            }

        hint_text = reason_hint or "已打开本地浏览器跳转四川大学统一身份认证，请在弹出窗口中手动完成登录..."
        print(f"[litget] {hint_text}", file=sys.stderr, flush=True)

        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=str(config.browser_profile_dir),
                channel=channel,
                headless=False,
                accept_downloads=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(WEBVPN_LOGIN_URL, wait_until="domcontentloaded")
                try:
                    await page.bring_to_front()
                except Exception:
                    pass

                deadline = time.monotonic() + effective_timeout
                logged_in = False
                closed_by_user = False
                sites_count = 0

                while time.monotonic() < deadline:
                    if not context.pages:
                        closed_by_user = True
                        break

                    # Check authenticated API directly on the context's cookie jar
                    try:
                        resp = await context.request.get(WEBVPN_NAV_CUSTOM_URL, timeout=5000)
                        if resp.status == 200:
                            payload = await resp.json()
                            if isinstance(payload, dict) and payload.get("code") == 0:
                                sites_resp = await context.request.get(WEBVPN_NAV_SITES_URL, timeout=8000)
                                if sites_resp.status == 200:
                                    sites_count = _save_site_list_cache(config, await sites_resp.json())
                                await export_context_storage_state(context, config)
                                logged_in = True
                                print("[litget] 四川大学统一身份认证登录成功，继续执行任务。", file=sys.stderr, flush=True)
                                break
                    except Exception:
                        pass

                    if not context.pages:
                        closed_by_user = True
                        break
                    await asyncio.sleep(1.0)

                if not logged_in:
                    if closed_by_user:
                        raise ScuAuthRequiredError("四川大学登录窗口在完成认证前被关闭。")
                    raise ScuAuthRequiredError(
                        f"等待人工登录超时（{int(effective_timeout)} 秒内未完成认证）。"
                    )

                return {
                    "authenticated": True,
                    "browser_channel": channel,
                    "storage_state_path": str(config.storage_state_path),
                    "browser_profile_dir": str(config.browser_profile_dir),
                    "cached_sites_count": sites_count,
                }
            finally:
                await context.close()
    finally:
        lock.release()


async def ensure_scu_session(
    config: AppConfig,
    *,
    headed: bool = False,
    auto_login: bool | None = None,
) -> dict[str, Any]:
    """Ensure a valid SCU WebVPN session exists, optionally prompting interactive login."""
    if headed:
        return {"authenticated": True, "mode": "headed"}

    if config.storage_state_path.is_file() and await _check_webvpn_session_via_httpx(config):
        return {"authenticated": True, "auto_logged_in": False}

    allow_auto = config.auto_login if auto_login is None else auto_login
    if not allow_auto:
        raise ScuAuthRequiredError("SCU institutional session is missing or expired.")

    res = await auth_login(
        config,
        skip_if_authenticated=True,
        reason_hint="检测到川大机构会话未登录或已失效，已自动弹出登录页等待人工登录...",
    )
    res["auto_logged_in"] = True
    return res


async def run_with_scu_auth_retry(
    operation: Callable[[], Awaitable[T]],
    config: AppConfig,
    *,
    headed: bool = False,
    auto_login: bool | None = None,
) -> T:
    """Run an institutional operation, popping up interactive login if session is missing or fails mid-flight."""
    prep = await ensure_scu_session(config, headed=headed, auto_login=auto_login)
    try:
        return await operation()
    except ScuAuthRequiredError:
        if headed:
            raise
        allow_auto = config.auto_login if auto_login is None else auto_login
        if not allow_auto or prep.get("auto_logged_in"):
            raise
        await auth_login(
            config,
            skip_if_authenticated=False,
            reason_hint="访问目标文献时川大认证已失效，已自动弹出登录页等待人工登录...",
        )
        return await operation()


def auth_logout(config: AppConfig) -> dict[str, Any]:
    """Clear local SCU browser profile, storage_state.json, and navigation caches."""
    removed: list[str] = []
    with FileLock(str(config.storage_lock_path), timeout=10):
        for p in (
            config.storage_state_path,
            config.site_list_cache_path,
            config.acl_cache_path,
        ):
            if p.is_file():
                p.unlink()
                removed.append(str(p))

        if config.browser_profile_dir.is_dir():
            shutil.rmtree(config.browser_profile_dir, ignore_errors=True)
            removed.append(str(config.browser_profile_dir))

    return {"authenticated": False, "removed": removed}


@asynccontextmanager
async def open_browser_context(
    config: AppConfig,
    *,
    headed: bool = False,
    require_auth: bool = True,
) -> AsyncIterator[tuple[BrowserContext, BrowserContext, Page]]:
    """Open either a persistent headed context or an isolated headless context backed by storage_state."""
    if require_auth and not config.storage_state_path.is_file() and not (
        headed and config.browser_profile_dir.is_dir()
    ):
        raise ScuAuthRequiredError(
            "SCU institutional session not initialized. Please run `litget auth login` first."
        )

    channel = detect_browser_channel()
    config.ensure_data_dir()

    async with async_playwright() as p:
        if headed:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=str(config.browser_profile_dir),
                channel=channel,
                headless=False,
                accept_downloads=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                yield context, context, page
            finally:
                try:
                    await export_context_storage_state(context, config)
                except Exception:
                    pass
                await context.close()
        else:
            browser = await p.chromium.launch(
                channel=channel,
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            state_arg = str(config.storage_state_path) if config.storage_state_path.is_file() else None
            context = await browser.new_context(
                storage_state=state_arg,
                accept_downloads=True,
            )
            try:
                page = await context.new_page()
                yield context, context, page
            finally:
                try:
                    if state_arg:
                        await export_context_storage_state(context, config)
                except Exception:
                    pass
                await context.close()
                await browser.close()
