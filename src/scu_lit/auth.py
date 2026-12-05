"""SCU session orchestration: status, terminal login, auto-login retry, and logout.

Login order when the WebVPN session is missing/expired:
1. Silent IdP SSO renewal over HTTP (nothing to type).
2. Terminal login with the configured SCU account (config.json or env override), or a human prompt.
   The image captcha is recognized by the optional local OCR first and typed by the user otherwise.
3. Non-interactive callers succeed only via step 1 or a captcha-free OCR/credential login; otherwise
   they fail fast with exit code 2 and a machine-readable reason.

A short cooldown is recorded after a rejected password so an agent loop cannot repeatedly try a
stale password and lock the account.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from typing import Any, Awaitable, Callable, TypeVar

from filelock import FileLock, Timeout

from .config import AppConfig, mask_username
from .environment import is_interactive
from .errors import ScuAuthRequiredError
from .session_store import check_webvpn_session, load_site_list_cache
from .terminal_auth import TerminalLoginError, http_sso_renew, terminal_login

T = TypeVar("T")

_COOLDOWN_REASONS = frozenset({"invalid_credentials", "account_locked"})


def auth_hint(config: AppConfig, reason: str = "") -> str:
    """Human-readable next step for `scu_auth_required` errors, tailored to a stable reason code."""
    if reason == "captcha_required":
        return (
            "统一身份认证当前要求图形验证码，自动 OCR 未完成。请本人在终端运行 `litget auth login`，"
            "验证码会以彩色字符画显示。"
        )
    if reason == "credentials_missing":
        return (
            "未找到可用的账号密码。请运行 `litget init` 完成初始化，"
            "或设置环境变量 LITGET_SCU_USERNAME / LITGET_SCU_PASSWORD。"
        )
    if reason == "login_required":
        return "当前没有有效登录会话。请运行 `litget init` 完成一次登录，然后重试原命令。"
    if reason == "invalid_credentials":
        return "已保存的账号或密码被拒绝。请运行 `litget init --force` 重新输入，或修改 config.json。"
    if reason == "credentials_rejected_recently":
        return "近期密码校验失败，已暂停自动登录以避免账号被锁定；请等待冷却结束，或由本人运行 `litget auth login`。"
    if reason == "login_busy":
        return "另一个登录进程正在进行；请等待其结束后重试。"
    if reason in ("two_factor_required", "password_change_required", "account_locked"):
        return "该账号需要在 id.scu.edu.cn 完成二次认证/改密/解锁后，再运行 `litget auth login`。"
    return (
        "请运行 `litget init` 配置账号密码，或由本人在终端执行 `litget auth login`"
        "（验证码可 OCR，失败时人工输入），登录成功后重新运行原命令。"
    )


def _session_paths(config: AppConfig) -> dict[str, Any]:
    return {"storage_state_path": str(config.storage_state_path), "data_dir": str(config.data_dir)}


# --------------------------------------------------------------------------- failure cooldown


def _failure_path(config: AppConfig):
    return config.data_dir / "auth_failure.json"


def _read_failure(config: AppConfig) -> dict[str, Any] | None:
    path = _failure_path(config)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _record_auth_failure(config: AppConfig, reason: str) -> None:
    """Remember a credential rejection so automatic retries cannot hammer the IdP."""
    if reason not in _COOLDOWN_REASONS:
        return
    config.ensure_data_dir()
    try:
        _failure_path(config).write_text(
            json.dumps({"at": time.time(), "reason": reason}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _clear_auth_failure(config: AppConfig) -> None:
    try:
        _failure_path(config).unlink(missing_ok=True)
    except OSError:
        pass


def _cooldown_remaining(config: AppConfig) -> float:
    data = _read_failure(config)
    if not data or data.get("reason") not in _COOLDOWN_REASONS:
        return 0.0
    try:
        failed_at = float(data.get("at") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    remaining = config.auth_failure_cooldown - (time.time() - failed_at)
    return max(0.0, remaining)


def auth_failure_status(config: AppConfig) -> dict[str, Any] | None:
    """Describe the last credential failure and any remaining auto-login cooldown."""
    data = _read_failure(config)
    if not data:
        return None
    return {
        "reason": data.get("reason"),
        "at": data.get("at"),
        "cooldown_remaining_sec": round(_cooldown_remaining(config), 1),
    }


# --------------------------------------------------------------------------- status / save / login


async def auth_status(config: AppConfig, *, try_silent_renew: bool = False) -> dict[str, Any]:
    """Check whether the persisted SCU WebVPN session is valid (optionally renew via IdP SSO)."""
    base = {
        "has_storage_state": config.storage_state_path.is_file(),
        "data_dir": str(config.data_dir),
        "config_path": str(config.config_path),
        "cached_sites_count": len(load_site_list_cache(config)),
        "credentials": config.credential_status(),
        "auto_login": config.auto_login,
        "captcha_ocr": config.captcha_ocr,
        "last_failure": auth_failure_status(config),
        "config_error": config.config_error or None,
    }
    if not base["has_storage_state"]:
        return {"authenticated": False, **base, "reason": "storage_state_missing"}
    if await check_webvpn_session(config):
        return {"authenticated": True, **base, "renewed": False}
    if try_silent_renew and await http_sso_renew(config):
        _clear_auth_failure(config)
        base["cached_sites_count"] = len(load_site_list_cache(config))
        return {"authenticated": True, **base, "renewed": True}
    return {"authenticated": False, **base, "renewed": False, "reason": "session_expired"}


def auth_save_credentials(username: str, password: str, *, config: AppConfig | None = None) -> dict[str, Any]:
    """Persist credentials in config.json, returning a status that never echoes secrets."""
    username = (username or "").strip()
    if not username:
        raise ValueError("学工号不能为空。")
    if not password:
        raise ValueError("密码不能为空。")
    cfg = config or AppConfig.load()
    saved = cfg.save_credentials(username, password)
    payload: dict[str, Any] = {
        "saved": saved,
        "username": mask_username(username),
        "config_path": str(cfg.config_path),
    }
    if not saved:
        payload["error"] = "config_write_failed"
    else:
        _clear_auth_failure(cfg)
    return payload


async def auth_login(
    config: AppConfig,
    timeout_sec: float | None = None,
    *,
    username: str | None = None,
    password: str | None = None,
    save: bool | None = None,
    skip_if_authenticated: bool = False,
    reason_hint: str | None = None,
) -> dict[str, Any]:
    """SCU login in the terminal (saved/provided credentials auto-filled; captcha typed by a human)."""
    config.ensure_data_dir()
    effective_timeout = timeout_sec or config.login_timeout
    interactive = is_interactive()
    # An agent must not hang for the full interactive timeout behind a human login.
    lock_wait = effective_timeout if interactive else min(effective_timeout, 30.0)

    # `thread_local=False` matters: acquire runs in a worker thread and release in the event loop.
    lock = FileLock(str(config.login_lock_path), timeout=max(0.1, lock_wait), thread_local=False)
    acquired = False
    try:
        try:
            await asyncio.to_thread(lock.acquire)
            acquired = True
        except Timeout:
            raise ScuAuthRequiredError(
                "另一个 `litget auth login` 进程正在登录，请稍后重试。",
                reason="login_busy",
                retry_after=5.0,
            ) from None

        if skip_if_authenticated and await check_webvpn_session(config):
            _clear_auth_failure(config)
            return {"authenticated": True, "method": "reused_session", **_session_paths(config)}
        if await http_sso_renew(config):
            _clear_auth_failure(config)
            return {"authenticated": True, "method": "sso_renew", **_session_paths(config)}

        # An explicit password (e.g. --password-stdin) is a deliberate retry: never block it.
        if password is None and not interactive:
            remaining = _cooldown_remaining(config)
            if remaining > 0:
                raise ScuAuthRequiredError(
                    f"上次保存的密码被拒绝；为避免账号被锁定，自动登录冷却中（约 {int(remaining) + 1} 秒）。",
                    reason="credentials_rejected_recently",
                    retry_after=remaining,
                )

        if interactive and reason_hint:
            print(f"[litget] {reason_hint}", file=sys.stderr, flush=True)
        try:
            res = await terminal_login(
                config,
                username=username,
                password=password,
                interactive=interactive,
                save=save,
            )
        except TerminalLoginError as exc:
            _record_auth_failure(config, exc.reason)
            raise
        _clear_auth_failure(config)
        res.update(_session_paths(config))
        res["cached_sites_count"] = res.get("cached_sites_count") or len(load_site_list_cache(config))
        return res
    finally:
        if acquired:
            lock.release()


async def ensure_scu_session(
    config: AppConfig,
    *,
    headed: bool = False,
    auto_login: bool | None = None,
) -> dict[str, Any]:
    """Ensure a valid SCU WebVPN session exists, logging in automatically when allowed."""
    if await check_webvpn_session(config):
        return {"authenticated": True, "auto_logged_in": False}

    allow_auto = config.auto_login if auto_login is None else auto_login
    if not allow_auto:
        if await http_sso_renew(config):
            return {"authenticated": True, "auto_logged_in": False, "renewed": True}
        raise ScuAuthRequiredError("SCU institutional session is missing or expired.", reason="auto_login_disabled")

    # An Agent/non-interactive call must fail fast with a single next step instead of trying
    # password/OCR/2FA/SSO flows that need a human.
    if not is_interactive():
        raise ScuAuthRequiredError(
            "SCU session is missing or expired; run `litget init` first.",
            reason="login_required",
        )

    res = await auth_login(
        config,
        skip_if_authenticated=True,
        reason_hint="检测到川大机构会话未登录或已失效，正在进行统一身份认证登录...",
    )
    res["auto_logged_in"] = True
    return res


async def run_with_scu_auth_retry(
    operation: Callable[[], Awaitable[T]],
    config: AppConfig,
    *,
    headed: bool = False,
    auto_login: bool | None = None,
    requires_scu_auth: bool = True,
) -> T:
    """Run an institutional operation, re-authenticating once if the session expires mid-flight."""
    if not requires_scu_auth:
        return await operation()
    prep = await ensure_scu_session(config, headed=headed, auto_login=auto_login)
    try:
        return await operation()
    except ScuAuthRequiredError:
        allow_auto = config.auto_login if auto_login is None else auto_login
        if not allow_auto or prep.get("auto_logged_in") or not is_interactive():
            raise
        await auth_login(
            config,
            skip_if_authenticated=False,
            reason_hint="访问目标文献时川大认证已失效，正在重新登录...",
        )
        return await operation()


def auth_logout(config: AppConfig, *, forget: bool = False) -> dict[str, Any]:
    """Clear the local SCU session; with `forget=True` also delete saved credentials."""
    removed: list[str] = []
    with FileLock(str(config.storage_lock_path), timeout=10):
        for p in (config.storage_state_path, config.site_list_cache_path, config.acl_cache_path, config.session_check_path):
            if p.is_file():
                p.unlink()
                removed.append(str(p))
        if config.browser_profile_dir.is_dir():
            shutil.rmtree(config.browser_profile_dir, ignore_errors=True)
            removed.append(str(config.browser_profile_dir))
    _clear_auth_failure(config)
    res: dict[str, Any] = {"authenticated": False, "removed": removed}
    if forget:
        res["credentials_deleted"] = config.delete_credentials()
        try:
            config.onboarding_path.unlink(missing_ok=True)
        except OSError:
            pass
    return res
