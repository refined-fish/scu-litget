"""Browser-free SCU WebVPN login over plain HTTP, for headless / SSH environments.

Flow:
1. WebVPN `auth/start` -> CAS login URL on SCU IDaaS (id.scu.edu.cn).
2. If an IdP SSO cookie is still valid, CAS redirects straight back with a ticket (silent renewal).
3. Otherwise username/password come from explicitly provided input, config.json/env, or an
   interactive prompt. The image captcha is recognized by the optional local `ddddocr` engine
   first; if OCR is unavailable/misreads, it falls back to the terminal image and a human. The
   password is SM2-encrypted exactly like the web page.
4. IDaaS access token -> CAS ticket -> WebVPN `auth/finish` -> cookies saved to storage_state.

Captcha text is used only for this login request and is never included in JSON output or saved
credentials; failed OCR attempts retry with a fresh image within the normal attempt budget.
"""

from __future__ import annotations

import base64
import getpass
import json
import re
import shutil
import sys
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from . import captcha_ocr, sm2
from .config import (
    SCU_IDAAS_ENTERPRISE_ID,
    WEBVPN_AUTH_FINISH_URL,
    WEBVPN_AUTH_LIST_URL,
    WEBVPN_AUTH_START_URL,
    WEBVPN_CAS_CALLBACK_URL,
    WEBVPN_CAS_EXTERNAL_ID,
    AppConfig,
    Credentials,
    mask_username,
)
from .errors import ScuAuthRequiredError
from .session_store import (
    get_device_id,
    merge_cookies_into_state,
    refresh_site_list_cache,
    session_client,
    webvpn_session_alive,
)

_API = "/api/public/bff/v1.2"
_SP_CODE_RE = re.compile(r"sp_code=([^&\"'\s]+)")
_APP_KEY_RE = re.compile(r"application_key=([^&\"'\s]+)")
_CLIENT_ID_RE = re.compile(r"client_id\s*:\s*\"([^\"]+)\"")
_INSTANCE_RE = re.compile(r"instanceId\s*:\s*\"([^\"]+)\"")


class TerminalLoginError(ScuAuthRequiredError):
    """Terminal login failed for a reason the user must resolve (bad credentials, 2FA, ...)."""


@dataclass(slots=True)
class ResolvedCredentials:
    """Username/password selected for one login attempt, plus where they came from."""

    username: str
    password: str
    source: str  # provided | env | config | prompt
    typed: bool  # a human typed the password in this attempt


def _resolve_credentials(
    username: str | None,
    password: str | None,
    saved: Credentials | None,
    *,
    interactive: bool,
    config_username: str = "",
) -> ResolvedCredentials:
    """Choose credentials without performing any network I/O.

    Priority: explicitly provided password -> config/env credentials -> interactive prompt. A
    non-interactive caller without saved creds fails fast with `credentials_missing`.
    """
    explicit_user = (username or "").strip()
    if password is not None:
        if not password:
            raise TerminalLoginError("未提供密码。", reason="password_required")
        user = explicit_user
        if not user and saved is not None:
            user = saved.username
        if not user:
            user = config_username.strip()
        if not user:
            raise ScuAuthRequiredError(
                "使用 --password-stdin 时必须同时提供 --username，或先配置过学工号。",
                reason="username_required",
            )
        return ResolvedCredentials(user, password, "provided", False)

    if saved is not None and (not explicit_user or explicit_user == saved.username):
        return ResolvedCredentials(saved.username, saved.password, str(saved.source), False)

    if not interactive:
        raise ScuAuthRequiredError(
            "未找到 config.json 中的账号密码，且当前不是可交互终端，无法自动登录。",
            reason="credentials_missing",
        )

    _say("\n[litget] 四川大学统一身份认证（终端登录）。密码经 SM2 加密后发送。")
    default_user = (explicit_user or config_username or "").strip()
    user = _ask(f"学工号{f' [{default_user}]' if default_user else ''}: ") or default_user
    if not user:
        raise TerminalLoginError("未输入学工号。", reason="credentials_missing")
    typed_password = getpass.getpass("密码: ", stream=sys.stderr)
    if not typed_password:
        raise TerminalLoginError("未输入密码。", reason="password_required")
    return ResolvedCredentials(user, typed_password, "prompt", True)


# --------------------------------------------------------------------------- terminal I/O


def _enable_windows_vt() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


def render_image_ansi(png_bytes: bytes, *, max_width: int | None = None) -> str:
    """Render a small image with 24-bit ANSI half blocks (two pixels per character cell)."""
    import pymupdf

    pix = pymupdf.Pixmap(png_bytes)
    if pix.alpha:
        pix = pymupdf.Pixmap(pix, 0)
    if pix.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    width, height, samples = pix.width, pix.height, pix.samples
    cols = max_width or shutil.get_terminal_size((100, 24)).columns - 2
    step = max(1, -(-width // max(cols, 10)))  # ceil division

    def px(x: int, y: int) -> tuple[int, int, int]:
        if y >= height:
            return 255, 255, 255
        i = (y * width + x) * 3
        return samples[i], samples[i + 1], samples[i + 2]

    lines: list[str] = []
    for y in range(0, height, 2 * step):
        row: list[str] = []
        for x in range(0, width, step):
            r1, g1, b1 = px(x, y)
            r2, g2, b2 = px(x, y + step)
            row.append(f"\x1b[38;2;{r1};{g1};{b1}m\x1b[48;2;{r2};{g2};{b2}m\u2580")
        lines.append("".join(row) + "\x1b[0m")
    return "\n".join(lines)


def _say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _ask(prompt: str) -> str:
    sys.stderr.write(prompt)
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line:
        raise TerminalLoginError("登录已取消（输入流已结束）。")
    return line.strip()


def _show_captcha(config: AppConfig, png_bytes: bytes) -> None:
    _enable_windows_vt()
    try:
        _say(render_image_ansi(png_bytes))
    except Exception:
        _say("[litget] 当前终端无法渲染验证码图像。")
    path = config.data_dir / "captcha.png"
    try:
        config.ensure_data_dir()
        path.write_bytes(png_bytes)
        _say(f"[litget] 若上方图像显示异常，可打开图片查看：{path}")
    except OSError:
        pass


def _cleanup_captcha(config: AppConfig) -> None:
    try:
        (config.data_dir / "captcha.png").unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------------- protocol helpers


def _origin(url: httpx.URL | str) -> str:
    u = httpx.URL(str(url))
    return f"{u.scheme}://{u.netloc.decode('ascii')}"


def _ticket_from(url: httpx.URL | str, callback_url: str) -> str | None:
    s = str(url)
    if not s.startswith(callback_url):
        return None
    vals = parse_qs(urlparse(s).query).get("ticket")
    return vals[0] if vals else None


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _login_token(data: dict[str, Any]) -> str | None:
    """Accept both observed IDaaS envelopes: `code == 200` or `success == true`."""
    payload = data.get("data")
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not token:
        return None
    explicit_ok = data.get("success") is True or str(data.get("code")) in ("200", "0")
    if data.get("success") is False:
        return None
    return str(token) if explicit_ok else None


def _login_error_detail(data: dict[str, Any]) -> str | None:
    payload = data.get("data")
    if isinstance(payload, dict):
        for key in ("error_description", "error", "msg"):
            if payload.get(key):
                return str(payload[key])
    for key in ("message", "msg", "error"):
        if data.get(key):
            return str(data[key])
    return None


async def _resolve_external_id(client: httpx.AsyncClient) -> str:
    try:
        data = _json(await client.get(WEBVPN_AUTH_LIST_URL))
        for item in ((data.get("data") or {}).get("list")) or []:
            if isinstance(item, dict) and item.get("authType") == 4 and item.get("externalId"):
                return str(item["externalId"])
    except httpx.HTTPError:
        pass
    return WEBVPN_CAS_EXTERNAL_ID


async def _start_cas(client: httpx.AsyncClient) -> tuple[str, str, str]:
    external_id = await _resolve_external_id(client)
    callback_url = WEBVPN_CAS_CALLBACK_URL.format(external_id=external_id)
    resp = await client.post(
        WEBVPN_AUTH_START_URL,
        json={"externalId": external_id, "data": json.dumps({"callbackUrl": callback_url})},
    )
    data = _json(resp)
    login_url = ((data.get("data") or {}).get("action") or {}).get("login_url")
    if data.get("code") != 0 or not login_url:
        raise ScuAuthRequiredError(
            f"WebVPN 拒绝发起统一认证：{data.get('message') or resp.status_code}",
            reason="webvpn_auth_start_failed",
        )
    return external_id, callback_url, str(login_url)


async def _finish(
    client: httpx.AsyncClient, config: AppConfig, external_id: str, callback_url: str, ticket: str
) -> int:
    payload = {"callbackUrl": callback_url, "ticket": ticket, "deviceId": get_device_id(config)}
    resp = await client.post(
        WEBVPN_AUTH_FINISH_URL,
        json={"externalId": external_id, "data": json.dumps(payload)},
        headers={"Referer": f"{callback_url}?ticket={ticket}"},
    )
    data = _json(resp)
    if data.get("code") != 0:
        raise ScuAuthRequiredError(
            f"WebVPN 认证回调失败：{data.get('message') or resp.status_code}",
            reason="webvpn_callback_failed",
        )
    if not await webvpn_session_alive(client):
        raise ScuAuthRequiredError(
            "WebVPN 回调成功但会话校验失败，可能需要额外的二次认证，请改用浏览器登录。",
            reason="webvpn_session_invalid",
        )
    sites = await refresh_site_list_cache(config, client)
    merge_cookies_into_state(config, client.cookies)
    return sites


# --------------------------------------------------------------------------- public API


async def http_sso_renew(config: AppConfig) -> bool:
    """Silently renew the WebVPN session when the IdP (CAS) SSO cookie is still valid."""
    if not config.storage_state_path.is_file():
        return False
    try:
        async with session_client(config, timeout=min(config.http_timeout, 3.0)) as client:
            external_id, callback_url, login_url = await _start_cas(client)
            resp = await client.get(login_url)
            ticket = _ticket_from(resp.url, callback_url)
            if not ticket:
                return False
            await _finish(client, config, external_id, callback_url, ticket)
            return True
    except (httpx.HTTPError, ScuAuthRequiredError):
        return False


def _ask_yes_no(prompt: str) -> bool:
    try:
        return _ask(prompt).strip().lower() in ("y", "yes", "是")
    except TerminalLoginError:
        return False


async def terminal_login(
    config: AppConfig,
    *,
    username: str | None = None,
    password: str | None = None,
    interactive: bool = True,
    offer_save: bool = True,
    save: bool | None = None,
    max_attempts: int = 5,
) -> dict[str, Any]:
    """Username/password(+captcha) login over HTTP in the terminal (no browser required).

    Saved credentials (config.json or env vars) are filled in automatically. A password can also be
    supplied explicitly (`litget auth login --password-stdin`). When the server asks for an image
    captcha, OCR is attempted first; with `interactive=False` a captcha requirement raises `ScuAuthRequiredError(reason="captcha_required")` instead of blocking.

    `save=True` persists the credentials after a fully successful login without prompting;
    `save=False` never saves; `save=None` asks only when a human typed the password.
    """
    async with session_client(config) as client:
        external_id, callback_url, login_url = await _start_cas(client)
        page = await client.get(login_url)

        ticket = _ticket_from(page.url, callback_url)
        if ticket:  # IdP session still valid: nothing to type
            sites = await _finish(client, config, external_id, callback_url, ticket)
            return {"authenticated": True, "method": "sso_renew", "cached_sites_count": sites}

        sp_code_m = _SP_CODE_RE.search(page.text)
        app_key_m = _APP_KEY_RE.search(page.text)
        if not sp_code_m or not app_key_m:
            raise ScuAuthRequiredError(
                "无法解析川大统一身份认证登录页（页面结构可能已更新）。", reason="idaas_page_changed"
            )
        sp_code, app_key = sp_code_m.group(1), app_key_m.group(1)
        origin = _origin(page.url)

        front = await client.get(f"{origin}/frontend/login")
        cid_m = _CLIENT_ID_RE.search(front.text)
        inst_m = _INSTANCE_RE.search(front.text)
        if not cid_m:
            raise ScuAuthRequiredError(
                "无法获取统一身份认证 client_id（页面结构可能已更新）。", reason="idaas_page_changed"
            )
        client_id = cid_m.group(1)
        enterprise_id = inst_m.group(1) if inst_m else SCU_IDAAS_ENTERPRISE_ID

        saved = config.credentials()
        resolved = _resolve_credentials(
            username,
            password,
            saved,
            interactive=interactive,
            config_username=config.username,
        )
        if interactive and resolved.source in ("env", "config"):
            _say(
                f"\n[litget] 使用已保存的账号 {mask_username(resolved.username)}（来源：{resolved.source}）登录四川大学统一身份认证。"
            )
        elif interactive and resolved.source == "provided":
            _say(f"\n[litget] 使用提供的账号 {mask_username(resolved.username)} 登录四川大学统一身份认证。")

        password_was_provided = password is not None
        saved_now = False
        save_error: str | None = None

        try:
            access_token: str | None = None
            for _ in range(max_attempts):
                ts = str(int(time.time() * 1000))
                pre = _json(
                    await client.get(
                        f"{origin}{_API}/pre_frontend_login", params={"_enterprise_id": enterprise_id, "timestamp": ts}
                    )
                )
                show_captcha = bool((pre.get("data") or {}).get("showCaptcha", True))

                key = _json(await client.post(f"{origin}{_API}/sm2_key")).get("data") or {}
                if not key.get("publicKey") or not key.get("code"):
                    raise ScuAuthRequiredError("获取 SM2 公钥失败，请稍后重试。", reason="sm2_key_failed")

                body: dict[str, Any] = {
                    "client_id": client_id,
                    "grant_type": "password",
                    "scope": "read",
                    "username": resolved.username,
                    "password": sm2.encrypt_password_b64(str(key["publicKey"]), resolved.password),
                    "_enterprise_id": enterprise_id,
                    "sm2_code": key["code"],
                }
                if show_captcha:
                    cap = (
                        _json(
                            await client.get(
                                f"{origin}{_API}/one_time_login/captcha",
                                params={"_enterprise_id": enterprise_id, "timestamp": ts},
                            )
                        ).get("data")
                        or {}
                    )
                    if not cap.get("captcha"):
                        raise ScuAuthRequiredError("获取图形验证码失败，请稍后重试。", reason="captcha_unavailable")
                    png = base64.b64decode(str(cap["captcha"]))
                    ocr_text = captcha_ocr.solve_captcha(png) if config.captcha_ocr else ""
                    if ocr_text:
                        if interactive:
                            _say("[litget] 本地 OCR 已识别验证码，正在尝试登录。")
                        body["cap_code"] = cap.get("code")
                        body["cap_text"] = ocr_text
                    elif not interactive:
                        raise ScuAuthRequiredError(
                            "统一身份认证要求图形验证码，自动 OCR 不可用或未识别；"
                            "需由本人在交互式终端运行 `litget auth login`。",
                            reason="captcha_required",
                        )
                    else:
                        _show_captcha(config, png)
                        text = _ask("请输入上图验证码（直接回车换一张）: ")
                        if not text:
                            continue
                        body["cap_code"] = cap.get("code")
                        body["cap_text"] = text

                resp = await client.post(f"{origin}{_API}/rest_token", json=body)
                data = _json(resp)
                token = _login_token(data)
                if token:
                    access_token = token
                    break

                detail = _login_error_detail(data)
                if detail == "invalid_captcha":
                    _say("[litget] 验证码错误，请重试。")
                    continue
                if detail in ("invalid_password", "invalid_user", "user_not_found"):
                    if not interactive or password_was_provided:
                        raise TerminalLoginError(
                            "川大账号或密码错误；请运行 `litget auth login` 重新输入，或运行 `litget auth save` 更新已保存的密码。",
                            reason="invalid_credentials",
                        )
                    _say("[litget] 学工号或密码错误。")
                    new_password = getpass.getpass("请重新输入密码（直接回车放弃）: ", stream=sys.stderr)
                    if not new_password:
                        raise TerminalLoginError("学工号或密码错误，登录已放弃。", reason="invalid_credentials")
                    resolved.password = new_password
                    resolved.source = "prompt"
                    resolved.typed = True
                    password_was_provided = False
                    continue
                if detail in ("invalid_locked", "locked", "user_locked"):
                    raise TerminalLoginError(
                        "账号已被统一身份认证锁定，请稍后在 id.scu.edu.cn 处理。", reason="account_locked"
                    )
                raise TerminalLoginError(f"统一身份认证拒绝登录：{detail or resp.status_code}")

            if not access_token:
                raise TerminalLoginError("多次尝试后仍未完成登录。", reason="login_attempts_exhausted")

            bearer = {"Authorization": f"Bearer {access_token}"}
            setting = (
                _json(await client.get(f"{origin}/api/bff/v1.2/commons/user_setting_info", headers=bearer)).get("data")
                or {}
            )
            if setting.get("locked"):
                raise TerminalLoginError(
                    "账号已被统一身份认证锁定，请稍后在 id.scu.edu.cn 处理。", reason="account_locked"
                )
            if setting.get("user2factor"):
                raise TerminalLoginError("该账号启用了二次认证，终端登录暂不支持。", reason="two_factor_required")
            pwd_info = (
                _json(await client.get(f"{origin}/api/bff/v1.2/commons/user_password_info", headers=bearer)).get("data")
                or {}
            )
            if pwd_info.get("needModifyPasswordOfFirstLogin") or pwd_info.get("needModifyPasswordOfPwdExpire"):
                raise TerminalLoginError(
                    "统一身份认证要求先修改密码，请登录 id.scu.edu.cn 完成修改后重试。",
                    reason="password_change_required",
                )

            await client.post(
                f"{origin}/api/bff/v1.2/commons/session/save", json={"access_token": access_token}, headers=bearer
            )
            # Built as a raw string on purpose: the web page passes sp_code verbatim (no re-encoding).
            sp_url = f"{origin}/api/bff/v1.2/commons/sp_logged?access_token={access_token}&sp_code={sp_code}&application_key={app_key}"
            final = await client.get(sp_url)
            ticket = _ticket_from(final.url, callback_url)
            if not ticket:
                raise ScuAuthRequiredError("统一身份认证成功，但未能取得 WebVPN CAS 票据。", reason="ticket_missing")

            sites = await _finish(client, config, external_id, callback_url, ticket)

            should_save = False
            if save is True:
                should_save = True
            elif save is None and resolved.typed and interactive and offer_save:
                should_save = _ask_yes_no(
                    f"是否将学工号与密码保存到 {config.config_path}，以便会话过期时自动填充？[y/N]: "
                )
            if should_save:
                saved_now = config.save_credentials(resolved.username, resolved.password)
                if saved_now:
                    _say(f"[litget] 已保存到 {config.config_path}。")
                else:
                    save_error = "config_write_failed"
                    _say("[litget] 配置写入失败，本次未保存。")

            _say("[litget] 四川大学统一身份认证登录成功。")
            if resolved.source in ("env", "config"):
                method = "saved_credentials"
            elif resolved.source == "provided":
                method = "provided_credentials"
            else:
                method = "terminal"
            already_saved = bool(
                saved is not None
                and resolved.username == saved.username
                and resolved.source in ("env", "config")
                and not resolved.typed
            )
            result: dict[str, Any] = {
                "authenticated": True,
                "method": method,
                "credential_source": resolved.source,
                "credentials_saved": bool(saved_now or already_saved),
                "cached_sites_count": sites,
            }
            if save_error:
                result["credentials_save_error"] = save_error
            return result
        finally:
            resolved.password = ""
            _cleanup_captcha(config)
