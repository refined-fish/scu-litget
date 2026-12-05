"""First-run onboarding: collect and persist the SCU account in the user config file.

The onboarding is skippable. It is triggered by the installer / `scu-litget setup` and, if skipped,
again on the next interactive `scu-litget` invocation. Non-interactive Agent calls never block on it.
"""

from __future__ import annotations

import getpass
import json
import sys
import time
from typing import Any

from . import __version__
from .auth import auth_login
from .config import AppConfig, ConfigError, mask_username, saved_username
from .environment import is_interactive
from .errors import ScuAuthRequiredError

STATE_VERSION = 1


def _state_path(config: AppConfig):
    return config.onboarding_path


def _say(message: str = "") -> None:
    print(message, file=sys.stderr, flush=True)


def _ask(prompt: str) -> str:
    sys.stderr.write(prompt)
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.strip()


def _ask_yes_no(prompt: str, *, default: bool = True) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        answer = _ask(f"{prompt} {suffix}: ").strip().lower()
    except EOFError:
        return False
    if not answer:
        return default
    return answer in ("y", "yes", "是", "1", "true")


def load_onboarding_state(config: AppConfig) -> dict[str, Any]:
    path = _state_path(config)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_onboarding_state(config: AppConfig, state: dict[str, Any]) -> None:
    config.ensure_data_dir()
    payload = {"version": STATE_VERSION, **state}
    tmp = _state_path(config).with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_state_path(config))
    except OSError:
        pass


def mark_completed(config: AppConfig, *, reason: str = "onboarding") -> None:
    _save_onboarding_state(
        config,
        {
            "completed": True,
            "completed_at": time.time(),
            "completed_by": reason,
            "skipped_at": 0,
            "app_version": __version__,
        },
    )


def mark_skipped(config: AppConfig) -> None:
    state = load_onboarding_state(config)
    state.update({"completed": False, "skipped_at": time.time(), "app_version": __version__})
    _save_onboarding_state(config, state)


def reset_onboarding(config: AppConfig) -> None:
    try:
        _state_path(config).unlink(missing_ok=True)
    except OSError:
        pass


def onboarding_status(config: AppConfig) -> dict[str, Any]:
    state = load_onboarding_state(config)
    creds = config.credential_status()
    return {
        "completed": bool(state.get("completed")),
        "skipped": bool(state.get("skipped_at")),
        "has_credentials": bool(creds.get("saved")),
        "credential_source": creds.get("source"),
        "config_path": str(config.config_path),
        "state_path": str(_state_path(config)),
    }


def needs_onboarding(config: AppConfig) -> bool:
    """True when no usable credentials exist (regardless of a previous skip/complete flag)."""
    return config.credentials() is None


async def _collect_credentials(config: AppConfig) -> tuple[str, str] | None:
    default_user = saved_username(config)
    try:
        user = _ask(f"学工号{f' [{default_user}]' if default_user else ''}: ").strip() or default_user
    except EOFError:
        return None
    if not user:
        _say("[scu-litget] 未输入学工号，初始化未完成。")
        return None
    while True:
        try:
            first = getpass.getpass("川大统一身份认证密码（输入不回显）: ", stream=sys.stderr)
            if not first:
                _say("[scu-litget] 未输入密码，初始化未完成。")
                return None
            second = getpass.getpass("再输入一次密码确认: ", stream=sys.stderr)
        except (EOFError, KeyboardInterrupt):
            return None
        if first == second:
            return user, first
        _say("[scu-litget] 两次密码不一致，请重新输入。")


async def run_onboarding(
    config: AppConfig,
    *,
    force: bool = False,
    allow_skip: bool = True,
    login_now: bool = True,
) -> dict[str, Any]:
    """Interactively save credentials to config.json. Returns a structured status, never the password."""
    if not force and not needs_onboarding(config):
        return {"status": "already_initialized", **onboarding_status(config)}
    if not is_interactive():
        return {"status": "deferred_non_interactive", **onboarding_status(config)}

    config.ensure_config_dir()
    _say("")
    _say("=" * 68)
    _say(" scu-litget 首次初始化")
    _say(" 保存四川大学统一身份认证账号密码，后续调用将自动维护机构通道登录态。")
    _say(f" 凭据将写入配置文件（明文，仅当前用户可读）：{config.config_path}")
    _say(" 请勿将该文件提交、同步或分享。")
    _say("=" * 68)
    if allow_skip:
        try:
            choice = _ask("现在完成初始化？[Y] 开始 / [s] 跳过，下次启动再提醒: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            choice = "s"
        if choice in ("s", "skip", "n", "no", "跳过"):
            mark_skipped(config)
            _say("[scu-litget] 已跳过；下次交互启动时会再次提醒。")
            return {"status": "skipped", **onboarding_status(config)}

    creds = await _collect_credentials(config)
    if creds is None:
        mark_skipped(config)
        return {"status": "skipped", **onboarding_status(config)}
    username, password = creds
    try:
        saved = config.save_credentials(username, password)
    except ConfigError as exc:
        saved = False
        _say(f"[scu-litget] 配置写入失败：{exc}")
    password = ""

    if not saved:
        _say(f"[scu-litget] 无法写入配置文件：{config.config_path}")
        _say("[scu-litget] 请检查目录权限；服务器环境可用 SCU_LITGET_USERNAME / SCU_LITGET_PASSWORD 注入。")
        mark_skipped(config)
        return {"status": "save_failed", **onboarding_status(config), "error": "config_write_failed"}

    mark_completed(config, reason="onboarding")
    _say(f"[scu-litget] 已保存账号 {mask_username(username)} 到 {config.config_path}。")

    login_result: dict[str, Any] | None = None
    if login_now and is_interactive():
        try:
            if _ask_yes_no("是否现在验证登录并建立机构会话？", default=True):
                login_result = await auth_login(config, reason_hint="正在验证川大账号并建立机构会话...")
        except ScuAuthRequiredError as exc:
            _say(f"[scu-litget] 首次验证登录未完成：{exc}")
            _say("[scu-litget] 账号已保存；之后运行 scu-litget 时会自动尝试登录。")
        except Exception as exc:
            _say(f"[scu-litget] 首次验证登录出错（账号已保存）：{type(exc).__name__}: {exc}")

    return {
        "status": "completed",
        **onboarding_status(config),
        "login": login_result,
    }


async def ensure_onboarding(config: AppConfig) -> dict[str, Any]:
    """Run onboarding on a normal startup only when needed and only for a human terminal."""
    if not needs_onboarding(config):
        return {"status": "already_initialized"}
    if not is_interactive():
        return {"status": "deferred_non_interactive"}
    return await run_onboarding(config)
