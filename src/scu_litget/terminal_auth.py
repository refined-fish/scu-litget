"""Browser-free SCU WebVPN login over plain HTTP via direct `id.scu.edu.cn` SSO.

Key design (verified against SCU IDaaS & WebVPN):
1. WebVPN `auth/start` returns a WebVPN-proxied CAS URL (`https-id-scu-edu-cn-443.webvpn...`).
   Rewriting that CAS URL back to direct `https://id.scu.edu.cn/...` (`from_webvpn_url`) and
   posting `b"{}"` (explicit `Content-Length`) to `POST https://id.scu.edu.cn/api/bff/v1.2/commons/session/save`
   plants the root IDaaS SSO cookies (`IDP_SEC_TOKEN`, `IDaaS_ID`, `JSESSIONID`) directly on
   `id.scu.edu.cn` and issues the CAS `ticket` on the very first 302 hop **without triggering
   proxy-induced `USER_TWO_FACTORY` SMS 2FA**.
2. Lossless multi-tier session renewal (`http_sso_renew`):
   - Level 1: Existing `id.scu.edu.cn` SSO cookies in `storage_state.json` -> direct CAS 302 ticket.
   - Level 2: Persisted `access_token` (`idaas_token.json`) -> `session/save` (`b"{}"`) -> CAS 302 ticket.
3. Full login (`terminal_login`):
   - Uses saved credentials (`config.json` / env) + local `ddddocr` captcha recognition so both
     interactive terminals and non-interactive Agent calls can authenticate automatically.
   - Retains interactive terminal fallback for image captcha and SMS/OTP 2FA if ever triggered by
     upstream risk control.
"""

from __future__ import annotations

import asyncio
import base64
import getpass
import json
import logging
import re
import shutil
import sys
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse, urlsplit

import httpx

from . import captcha_ocr, sm2
from .config import (
    DEFAULT_UA,
    SCU_IDAAS_CLIENT_ID,
    SCU_IDAAS_ENTERPRISE_ID,
    SCU_ID_HOST,
    WEBVPN_AUTH_FINISH_URL,
    WEBVPN_AUTH_LIST_URL,
    WEBVPN_AUTH_START_URL,
    WEBVPN_CAS_CALLBACK_URL,
    WEBVPN_CAS_EXTERNAL_ID,
    WEBVPN_USER_INFO_URL,
    AppConfig,
    Credentials,
    mask_username,
)
from .errors import ScuAuthRequiredError
from .session_store import (
    clear_idaas_token,
    get_device_id,
    load_idaas_token,
    merge_cookies_into_state,
    refresh_site_list_cache,
    save_idaas_token,
    session_client,
    webvpn_session_alive,
)
from .webvpn import from_webvpn_url

_API = "/api/public/bff/v1.2"
_SP_CODE_RE = re.compile(r"sp_code=([^&\"'\s]+)")
_APP_KEY_RE = re.compile(r"application_key=([^&\"'\s]+)")
_CLIENT_ID_RE = re.compile(r"client_id\s*:\s*\"([^\"]+)\"")
_INSTANCE_RE = re.compile(r"instanceId\s*:\s*\"([^\"]+)\"")
_META_REFRESH_URL_RE = re.compile(
    r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+content=["'][^"']*url=([^"'>\s]+)""",
    re.IGNORECASE,
)
_JS_LOCATION_URL_RE = re.compile(r"""(?:window\.)?location(?:\.href)?\s*=\s*["']([^"']+)["']""")
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})

logger = logging.getLogger(__name__)


class TerminalLoginError(ScuAuthRequiredError):
    """Terminal login failed for a reason the user must resolve (bad credentials, 2FA, ...)."""


@dataclass(slots=True)
class ResolvedCredentials:
    """Username/password selected for one login attempt, plus where they came from."""

    username: str
    password: str
    source: str  # provided | env | config | prompt
    typed: bool


def _resolve_credentials(
    username: str | None,
    password: str | None,
    saved: Credentials | None,
    *,
    interactive: bool,
    config_username: str = "",
) -> ResolvedCredentials:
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

    _say("\n[scu-litget] 四川大学统一身份认证（终端登录）。密码经 SM2 加密后发送。")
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
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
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
    step = max(1, -(-width // max(cols, 10)))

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
        _say("[scu-litget] 当前终端无法渲染验证码图像。")
    path = config.data_dir / "captcha.png"
    try:
        config.ensure_data_dir()
        path.write_bytes(png_bytes)
        _say(f"[scu-litget] 若上方图像显示异常，可打开图片查看：{path}")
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


def _id_headers(origin: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": origin,
        "Referer": f"{origin}/frontend/login",
        "User-Agent": DEFAULT_UA,
    }
    if extra:
        headers.update(extra)
    return headers


def _clear_origin_cookies(client: httpx.AsyncClient, host: str) -> None:
    """Remove stale IdP cookies before password login while preserving WebVPN/publisher cookies."""
    jar = getattr(client, "cookies", None)
    raw_jar = getattr(jar, "jar", None)
    if raw_jar is None:
        return
    target = host.lower().lstrip(".")
    kept = [
        c
        for c in list(raw_jar)
        if not (
            (c.domain or "").lstrip(".").lower().removesuffix(".local") == target
            or (c.domain or "").lstrip(".").lower().removesuffix(".local").endswith("." + target)
        )
    ]
    raw_jar.clear()
    for c in kept:
        raw_jar.set_cookie(c)


def _ticket_from(url: httpx.URL | str, callback_url: str) -> str | None:
    s = str(url)
    parsed = urlparse(s)
    cb_parsed = urlparse(callback_url)
    if not s.startswith(callback_url):
        if not cb_parsed.path or not (parsed.path or "").startswith(cb_parsed.path):
            return None
    vals = parse_qs(parsed.query).get("ticket")
    return vals[0] if vals else None


def _ticket_from_response(resp: httpx.Response, callback_url: str) -> str | None:
    ticket = _ticket_from(resp.url, callback_url)
    if ticket:
        return ticket
    for hist in getattr(resp, "history", ()) or ():
        ticket = _ticket_from(hist.url, callback_url)
        if ticket:
            return ticket
        headers = getattr(hist, "headers", None)
        loc = headers.get("location") if headers is not None else None
        if loc:
            ticket = _ticket_from(loc, callback_url)
            if ticket:
                return ticket
    body = getattr(resp, "text", "") or ""
    if not body:
        return None
    for pattern in (_META_REFRESH_URL_RE, _JS_LOCATION_URL_RE):
        m = pattern.search(body)
        if m:
            ticket = _ticket_from(m.group(1), callback_url)
            if ticket:
                return ticket
    return None


async def _follow_cas_redirects(
    client: httpx.AsyncClient,
    start_url: str,
    callback_url: str,
    *,
    headers: dict[str, str] | None = None,
    max_hops: int = 12,
) -> tuple[str | None, httpx.Response | None]:
    """Step-by-step redirect follower that strips cross-origin auth headers and stops on CAS ticket."""
    curr_url = start_url
    curr_headers = dict(headers or {"User-Agent": DEFAULT_UA})
    prev_origin: tuple[str, str] | None = None
    last_resp: httpx.Response | None = None

    for _ in range(max_hops):
        ticket = _ticket_from(curr_url, callback_url)
        if ticket:
            return ticket, last_resp

        parsed = urlsplit(curr_url)
        origin = (parsed.scheme.lower(), parsed.netloc.lower())
        if prev_origin is not None and origin != prev_origin:
            curr_headers = {
                k: v for k, v in curr_headers.items() if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
            }

        resp = await client.get(curr_url, headers=curr_headers, follow_redirects=False)
        last_resp = resp
        ticket = _ticket_from_response(resp, callback_url)
        if ticket:
            return ticket, resp

        status = getattr(resp, "status_code", 200)
        resp_headers = getattr(resp, "headers", None)
        loc = (resp_headers.get("Location") or resp_headers.get("location")) if resp_headers is not None else None
        if status not in (301, 302, 303, 307, 308) or not loc:
            return None, resp

        next_url = urljoin(str(resp.url), loc.replace(" ", "%20"))
        ticket = _ticket_from(next_url, callback_url)
        if ticket:
            return ticket, resp
        curr_url = next_url
        prev_origin = origin

    return None, last_resp


_SAFE_DIAG_KEYS = ("sp_success", "twoFactoryTarget", "SP_login", "message", "error", "error_description", "code")


def _describe_landing(resp: httpx.Response | None) -> tuple[str, bool]:
    """Return `(redacted_location, is_explicit_2fa)` without leaking tokens, tickets or sp_code."""
    if resp is None:
        return "no_response", False
    parsed = urlparse(str(resp.url))
    frag = parsed.fragment or ""
    frag_route, _, frag_qs = frag.partition("?")
    merged_qs: dict[str, list[str]] = {}
    for qs in (parsed.query, frag_qs):
        if qs:
            merged_qs.update(parse_qs(qs))
    safe_params = {k: merged_qs[k][0][:80] for k in _SAFE_DIAG_KEYS if merged_qs.get(k)}
    route_part = f"#{frag_route}" if frag_route else ""
    base = f"{parsed.netloc}{parsed.path}{route_part}"
    if safe_params:
        kv = ", ".join(f"{k}={v}" for k, v in safe_params.items())
        desc = f"{base} ({kv})"
    else:
        desc = base
    low_route = frag_route.lower()
    is_2fa = (
        "second/auth" in low_route
        or "applicationtwofactor" in low_route
        or "twoFactoryTarget" in safe_params
    )
    return desc, is_2fa


def _extract_spa_redirect_url(resp: httpx.Response | None, origin: str) -> str | None:
    if resp is None:
        return None
    frag = urlparse(str(resp.url)).fragment or ""
    frag_route, _, frag_qs = frag.partition("?")
    if "loginaccess" not in frag_route.lower() or not frag_qs:
        return None
    params = parse_qs(frag_qs)
    if (params.get("sp_success") or [""])[0].lower() == "false":
        return None
    raw_redir = (params.get("redirectUrl") or [""])[0]
    if not raw_redir:
        return None
    target = unquote(raw_redir)
    if origin != "https://id.scu.edu.cn" and target.startswith("https://id.scu.edu.cn/"):
        target = origin + target.removeprefix("https://id.scu.edu.cn")
    return target


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _api_ok(data: dict[str, Any]) -> bool:
    if data.get("success") is False:
        return False
    if str(data.get("code")) in ("200", "0"):
        return True
    return data.get("success") is True and data.get("code") in (None, "")


def _login_token(data: dict[str, Any]) -> str | None:
    payload = data.get("data")
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not token:
        return None
    return str(token) if _api_ok(data) else None


def _mask_phone(phone: str) -> str:
    value = phone.strip()
    if not value or "*" in value:
        return value
    if len(value) >= 7:
        return f"{value[:3]}****{value[-4:]}"
    return mask_username(value)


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
            f"WebVPN 拒绝发起统一认证：{data.get('message') or getattr(resp, 'status_code', '?')}",
            reason="webvpn_auth_start_failed",
        )
    return external_id, callback_url, str(login_url)


async def _fetch_sm2_key(client: httpx.AsyncClient, origin: str, headers: dict[str, str]) -> dict[str, Any]:
    """Fetch SM2 public key with explicit `b"{}"` payload and up to 3 retries."""
    for attempt in range(3):
        if attempt > 0:
            await asyncio.sleep(0.4)
        try:
            resp = await client.post(f"{origin}{_API}/sm2_key", headers=headers, content=b"{}")
            key = _json(resp).get("data") or {}
            if isinstance(key, dict) and key.get("publicKey") and key.get("code"):
                return key
        except httpx.HTTPError:
            continue
    raise ScuAuthRequiredError("获取 SM2 公钥失败，请稍后重试。", reason="sm2_key_failed")


async def _save_idaas_session(
    client: httpx.AsyncClient, origin: str, access_token: str, api_headers: dict[str, str]
) -> tuple[bool, bool]:
    """Bind IDaaS SSO root cookies via `session/save` with `b"{}"`.

    Returns `(save_ok, token_expired)`.
    """
    resp = await client.post(
        f"{origin}/api/bff/v1.2/commons/session/save",
        content=b"{}",
        headers={**api_headers, "Authorization": f"Bearer {access_token}"},
    )
    status = getattr(resp, "status_code", 200)
    data = _json(resp)
    expired = status in (401, 403) or str(data.get("error") or "").lower() == "invalid_token"
    return _api_ok(data) and not expired, expired


async def _exchange_cas_ticket(
    client: httpx.AsyncClient,
    *,
    origin: str,
    access_token: str,
    sp_code: str,
    app_key: str,
    callback_url: str,
    cas_url: str,
) -> tuple[str | None, str, str, bool, bool]:
    """Exchange a bound IDaaS session (or `access_token` + `sp_code`) for a WebVPN CAS `ticket`."""
    # 1) Direct CAS redirect exchange (works on Hop 0 once `session/save` planted cookies on `id.scu.edu.cn`)
    ticket, cas_resp = await _follow_cas_redirects(client, cas_url, callback_url)
    if ticket:
        return ticket, "", "", False, False
    cas_landing, cas_2fa = _describe_landing(cas_resp)

    # 2) Secondary exchange via `sp_logged` when `sp_code` & `app_key` are available
    sp_landing = ""
    sp_is_2fa = False
    if sp_code and app_key:
        sp_url = (
            f"{origin}/api/bff/v1.2/commons/sp_logged"
            f"?access_token={quote(access_token, safe='')}"
            f"&sp_code={quote(sp_code, safe='')}"
            f"&application_key={quote(app_key, safe='')}"
        )
        ticket, sp_resp = await _follow_cas_redirects(client, sp_url, callback_url)
        if ticket:
            return ticket, "", cas_landing, False, False
        sp_landing, sp_is_2fa = _describe_landing(sp_resp)
        spa_redir = _extract_spa_redirect_url(sp_resp, origin)
        if spa_redir:
            ticket, hop_resp = await _follow_cas_redirects(client, spa_redir, callback_url)
            if ticket:
                return ticket, "", cas_landing, False, False
            sp_landing, hop_2fa = _describe_landing(hop_resp)
            sp_is_2fa = sp_is_2fa or hop_2fa

    combined = f"{sp_landing} {cas_landing}"
    is_app_target = "APPLICATION_TWO_FACTORY" in combined or "applicationtwofactor" in combined.lower()
    return None, sp_landing, cas_landing, (sp_is_2fa or cas_2fa), is_app_target


async def _complete_idaas_two_factor(
    client: httpx.AsyncClient,
    *,
    origin: str,
    access_token: str,
    enterprise_id: str,
    app_key: str,
    api_headers: dict[str, str],
    interactive: bool,
    app_target: bool = False,
    max_otp_attempts: int = 4,
) -> None:
    """Complete SCU IDaaS SMS or mobile dynamic OTP / push 2FA in an interactive terminal."""
    if not interactive:
        raise TerminalLoginError(
            "统一身份认证要求完成二次认证（短信或动态口令），请由本人在交互式终端运行 `scu-litget auth login` 完成一次登录。",
            reason="two_factor_required",
        )

    auth_headers = {**api_headers, "Authorization": f"Bearer {access_token}"}
    select_params = {"twoFactoryTarget": "APPLICATION_TWO_FACTORY"} if app_target else None
    sel_resp = await client.get(
        f"{origin}/api/bff/v1.2/2factor/select",
        params=select_params,
        headers=auth_headers,
    )
    sel_json = _json(sel_resp)
    sel_data = sel_json.get("data")
    if not _api_ok(sel_json) or not isinstance(sel_data, dict):
        detail = _login_error_detail(sel_json) or str(getattr(sel_resp, "status_code", "?"))
        raise TerminalLoginError(f"无法获取统一身份认证二次验证配置：{detail}", reason="two_factor_required")

    is_app_otp = bool(sel_data.get("isApp2Factor"))
    bind_phone = bool(sel_data.get("bindPhoneNumber"))
    has_device = bool(sel_data.get("hasCurrentDevice"))
    verify_code = str(sel_data.get("verifyCode") or "").strip()
    raw_form = sel_data.get("formDto")
    form_dto: dict[str, Any] = dict(raw_form) if isinstance(raw_form, dict) else {}
    ent_id = str(form_dto.get("enterpriseId") or enterprise_id)
    bind_offline = bool(form_dto.get("bindOffineDevices", False))

    last_sms_error = ""

    async def _send_sms(*, is_resend: bool = False) -> bool:
        nonlocal last_sms_error
        sms_body: dict[str, Any] = {"access_token": access_token}
        if app_target and app_key:
            sms_body["twoFactoryTarget"] = "APPLICATION_TWO_FACTORY"
            sms_body["key"] = app_key
        sms_resp = await client.post(
            f"{origin}/api/bff/v1.2/2factor/send_sms",
            json=sms_body,
            headers=auth_headers,
        )
        sms_json = _json(sms_resp)
        sms_data = sms_json.get("data")
        if isinstance(sms_data, dict) and sms_data.get("bindPhoneNumber") is False:
            raise TerminalLoginError(
                "该账号开启了短信二次认证但尚未绑定手机号，请先登录 id.scu.edu.cn 绑定手机号。",
                reason="two_factor_required",
            )
        if _api_ok(sms_json):
            last_sms_error = ""
            return True
        last_sms_error = _login_error_detail(sms_json) or f"HTTP {getattr(sms_resp, 'status_code', '?')}"
        if is_resend:
            _say(f"[scu-litget] 重发短信未成功：{last_sms_error}")
        else:
            _say(f"[scu-litget] 发送短信提示：{last_sms_error}（若手机已收到有效验证码，可直接输入）。")
        return False

    if not is_app_otp:
        if not bind_phone:
            raise TerminalLoginError(
                "该账号开启了短信二次认证但尚未绑定手机号，请先登录 id.scu.edu.cn 绑定手机号。",
                reason="two_factor_required",
            )
        masked_phone = ""
        try:
            uinfo_resp = await client.get(
                f"{origin}/api/bff/v1.2/2factor/sms/idv/user_info",
                headers=auth_headers,
            )
            raw_phone = (_json(uinfo_resp).get("data") or {}).get("phoneNumber")
            if raw_phone:
                masked_phone = _mask_phone(str(raw_phone))
        except httpx.HTTPError:
            pass
        if await _send_sms(is_resend=False):
            target_desc = f"手机 {masked_phone}" if masked_phone else "绑定手机"
            _say(f"[scu-litget] 统一身份认证要求短信二次验证，验证码已发送至{target_desc}。")
    elif has_device and verify_code:
        _say("[scu-litget] 统一身份认证要求手机令牌二次验证（可输入动态口令，或在手机端确认后输入 c 检查结果）。")
    else:
        _say("[scu-litget] 统一身份认证要求手机令牌二次验证。")

    otp_tries = 0
    for _ in range(max_otp_attempts + 6):
        if not is_app_otp:
            prompt = "请输入短信验证码（输入 r 重发，直接回车放弃）: "
        elif has_device and verify_code:
            prompt = "请输入 6 位动态口令（输入 c 检查手机确认状态，直接回车放弃）: "
        else:
            prompt = "请输入 6 位动态口令（直接回车放弃）: "

        answer = _ask(prompt).strip()
        if not answer:
            suffix = f"（{last_sms_error}）" if last_sms_error else ""
            raise TerminalLoginError(f"已取消二次认证{suffix}。", reason="two_factor_required")

        low = answer.lower()
        if not is_app_otp and low in ("r", "resend"):
            if await _send_sms(is_resend=True):
                _say("[scu-litget] 短信验证码已重新发送。")
            continue

        if is_app_otp and has_device and verify_code and low in ("c", "confirm"):
            confirm_params: dict[str, Any] = {"verifyCode": verify_code}
            if app_target and app_key:
                confirm_params["purchaseId"] = app_key
                confirm_params["sp_login"] = "true"
            c_resp = await client.get(
                f"{origin}/api/bff/v1.2/2factor/verify/confirm",
                params=confirm_params,
                headers=auth_headers,
            )
            c_data = _json(c_resp).get("data")
            if isinstance(c_data, dict) and c_data.get("result") == "ALLOW":
                _say("[scu-litget] 手机端已确认二次认证。")
                return
            _say("[scu-litget] 尚未检测到手机端确认通过，请在手机上点击允许后再输入 c，或直接输入动态口令。")
            continue

        otp_tries += 1
        otp_body: dict[str, Any] = {
            **form_dto,
            "otpCode": answer,
            "enterpriseId": ent_id,
            "bindOffineDevices": bind_offline,
        }
        if app_target and app_key:
            otp_body["purchaseId"] = app_key
            otp_body["sp_login"] = True

        otp_resp = await client.post(
            f"{origin}/api/bff/v1.2/2factor/otpcode",
            json=otp_body,
            headers=auth_headers,
        )
        otp_json = _json(otp_resp)
        if _api_ok(otp_json):
            _say("[scu-litget] 二次认证通过。")
            return

        detail = _login_error_detail(otp_json) or f"HTTP {getattr(otp_resp, 'status_code', '?')}"
        if otp_tries >= max_otp_attempts:
            raise TerminalLoginError(
                f"多次二次认证校验未通过（{detail}），请重新运行 `scu-litget auth login`。",
                reason="two_factor_required",
            )
        _say(f"[scu-litget] 验证码校验未通过：{detail}，请重试。")

    raise TerminalLoginError("二次认证操作次数过多，请重新运行 `scu-litget auth login`。", reason="two_factor_required")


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
            f"WebVPN 认证回调失败：{data.get('message') or getattr(resp, 'status_code', '?')}",
            reason="webvpn_callback_failed",
        )
    if not await webvpn_session_alive(client):
        uinfo: dict[str, Any] = {}
        try:
            uresp = await client.get(WEBVPN_USER_INFO_URL, headers={"Accept": "application/json"})
            raw_uinfo = _json(uresp).get("data")
            if isinstance(raw_uinfo, dict):
                uinfo = raw_uinfo
        except httpx.HTTPError:
            pass
        if uinfo.get("needTriggerTFA"):
            raise ScuAuthRequiredError(
                "川大 WebVPN 触发了二次认证（needTriggerTFA），终端登录暂不支持；"
                "可在有桌面的环境运行 `scu-litget open <doi> --webvpn` 完成一次浏览器认证。",
                reason="two_factor_required",
            )
        if uinfo.get("needChangePwd"):
            raise ScuAuthRequiredError(
                "川大 WebVPN 要求先修改默认密码，请在浏览器访问 webvpn.scu.edu.cn 修改后重试。",
                reason="password_change_required",
            )
        raise ScuAuthRequiredError(
            "WebVPN 回调成功但会话校验失败，可能需要额外的二次认证，请改用浏览器登录。",
            reason="webvpn_session_invalid",
        )
    sites = await refresh_site_list_cache(config, client)
    merge_cookies_into_state(config, client.cookies)
    return sites


# --------------------------------------------------------------------------- public API


async def http_sso_renew(config: AppConfig) -> bool:
    """Losslessly renew the WebVPN session via direct IdP cookies or persisted `access_token`."""
    saved_token = load_idaas_token(config)
    if not config.storage_state_path.is_file() and not saved_token:
        return False
    try:
        async with session_client(config, timeout=min(config.http_timeout, 5.0)) as client:
            external_id, callback_url, raw_login_url = await _start_cas(client)
            cas_url = from_webvpn_url(raw_login_url)

            # Level 1: Direct CAS redirect using surviving IdP cookies (`IDP_SEC_TOKEN` / `IDaaS_ID`)
            ticket, _ = await _follow_cas_redirects(client, cas_url, callback_url)
            if ticket:
                await _finish(client, config, external_id, callback_url, ticket)
                return True

            # Level 2: Re-bind IdP root cookies using persisted `access_token` (`b"{}"`)
            if saved_token:
                origin = _origin(cas_url)
                save_ok, expired = await _save_idaas_session(
                    client, origin, saved_token, _id_headers(origin)
                )
                if expired:
                    clear_idaas_token(config)
                elif save_ok:
                    ticket, _ = await _follow_cas_redirects(client, cas_url, callback_url)
                    if ticket:
                        await _finish(client, config, external_id, callback_url, ticket)
                        return True
            return False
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
    """Authenticate with SCU IDaaS directly (`id.scu.edu.cn`) and establish the WebVPN session."""
    async with session_client(config) as client:
        external_id, callback_url, raw_login_url = await _start_cas(client)
        # Rewrite WebVPN-proxied CAS URL (`https-id-scu-edu-cn-443.webvpn...`) to direct `https://id.scu.edu.cn/...`
        # so IDaaS receives direct first-party requests and does not trigger proxy-induced 2FA.
        cas_url = from_webvpn_url(raw_login_url)
        try:
            ticket, page = await _follow_cas_redirects(client, cas_url, callback_url)
        except httpx.HTTPError:
            # Fallback to raw_login_url only if direct `id.scu.edu.cn` is network-unreachable.
            cas_url = raw_login_url
            ticket, page = await _follow_cas_redirects(client, cas_url, callback_url)

        if ticket:
            sites = await _finish(client, config, external_id, callback_url, ticket)
            return {"authenticated": True, "method": "sso_renew", "cached_sites_count": sites}

        page_text = getattr(page, "text", "") if page is not None else ""
        sp_code_m = _SP_CODE_RE.search(page_text)
        app_key_m = _APP_KEY_RE.search(page_text)
        sp_code = sp_code_m.group(1) if sp_code_m else ""
        app_key = app_key_m.group(1) if app_key_m else ""
        origin = _origin(page.url if page is not None else cas_url)

        client_id = SCU_IDAAS_CLIENT_ID
        enterprise_id = SCU_IDAAS_ENTERPRISE_ID
        try:
            front = await client.get(f"{origin}/frontend/login")
            cid_m = _CLIENT_ID_RE.search(front.text)
            inst_m = _INSTANCE_RE.search(front.text)
            if cid_m:
                client_id = cid_m.group(1)
            if inst_m:
                enterprise_id = inst_m.group(1)
        except httpx.HTTPError:
            pass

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
                f"\n[scu-litget] 使用已保存的账号 {mask_username(resolved.username)}（来源：{resolved.source}）登录四川大学统一身份认证。"
            )
        elif interactive and resolved.source == "provided":
            _say(f"\n[scu-litget] 使用提供的账号 {mask_username(resolved.username)} 登录四川大学统一身份认证。")

        password_was_provided = password is not None
        saved_now = False
        save_error: str | None = None
        api_headers = _id_headers(origin)

        try:
            _clear_origin_cookies(client, urlparse(origin).hostname or SCU_ID_HOST)
            access_token: str | None = None
            for _ in range(max_attempts):
                ts = str(int(time.time() * 1000))
                show_captcha = True
                try:
                    pre = _json(
                        await client.get(
                            f"{origin}{_API}/pre_frontend_login",
                            params={"_enterprise_id": enterprise_id, "timestamp": ts},
                            headers=api_headers,
                        )
                    )
                    if isinstance(pre.get("data"), dict) and "showCaptcha" in pre["data"]:
                        show_captcha = bool(pre["data"]["showCaptcha"])
                except httpx.HTTPError:
                    show_captcha = True

                # Ensure no SPA pre-login JSESSIONID forces interactive 2FA on `session/save`.
                _clear_origin_cookies(client, urlparse(origin).hostname or SCU_ID_HOST)
                key = await _fetch_sm2_key(client, origin, api_headers)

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
                                headers=api_headers,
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
                            _say("[scu-litget] 本地 OCR 已识别验证码，正在尝试登录。")
                        body["cap_code"] = cap.get("code")
                        body["cap_text"] = ocr_text
                    elif not interactive:
                        raise ScuAuthRequiredError(
                            "统一身份认证要求图形验证码，自动 OCR 不可用或未识别；"
                            "需由本人在交互式终端运行 `scu-litget auth login`。",
                            reason="captcha_required",
                        )
                    else:
                        _show_captcha(config, png)
                        text = _ask("请输入上图验证码（直接回车换一张）: ")
                        if not text:
                            continue
                        body["cap_code"] = cap.get("code")
                        body["cap_text"] = text

                raw_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
                resp = await client.post(
                    f"{origin}{_API}/rest_token",
                    content=raw_body,
                    headers=api_headers,
                )
                data = _json(resp)
                token = _login_token(data)
                if token:
                    access_token = token
                    break

                detail = _login_error_detail(data)
                if detail == "invalid_captcha":
                    if interactive:
                        _say("[scu-litget] 验证码错误，正在换一张重试。")
                    continue
                if detail in ("invalid_password", "invalid_user", "user_not_found"):
                    if not interactive or password_was_provided:
                        raise TerminalLoginError(
                            "川大账号或密码错误；请运行 `scu-litget auth login` 重新输入，或运行 `scu-litget auth save` 更新密码。",
                            reason="invalid_credentials",
                        )
                    _say("[scu-litget] 学工号或密码错误。")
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
                raise TerminalLoginError(f"统一身份认证拒绝登录：{detail or getattr(resp, 'status_code', '?')}")

            if not access_token:
                raise TerminalLoginError("多次尝试后仍未完成登录。", reason="login_attempts_exhausted")

            save_idaas_token(config, access_token)

            # Bind root IdP cookies immediately after `rest_token` (matches direct SSO flow) and
            # exchange the CAS ticket before touching SPA-only user_setting endpoints.
            save_ok, _ = await _save_idaas_session(client, origin, access_token, api_headers)
            completed_user_2fa = False
            completed_any_2fa = False
            has_user_2factor = False

            ticket: str | None = None
            sp_landing = ""
            cas_landing = ""
            sp_is_2fa = False
            is_app_2fa_target = False

            if save_ok:
                ticket, sp_landing, cas_landing, sp_is_2fa, is_app_2fa_target = await _exchange_cas_ticket(
                    client,
                    origin=origin,
                    access_token=access_token,
                    sp_code=sp_code,
                    app_key=app_key,
                    callback_url=callback_url,
                    cas_url=cas_url,
                )

            if not ticket:
                bearer_headers = {**api_headers, "Authorization": f"Bearer {access_token}"}
                setting: dict[str, Any] = {}
                try:
                    raw_setting = _json(
                        await client.get(f"{origin}/api/bff/v1.2/commons/user_setting_info", headers=bearer_headers)
                    ).get("data")
                    if isinstance(raw_setting, dict):
                        setting = raw_setting
                except httpx.HTTPError:
                    pass
                if setting.get("locked"):
                    raise TerminalLoginError(
                        "账号已被统一身份认证锁定，请稍后在 id.scu.edu.cn 处理。", reason="account_locked"
                    )
                has_user_2factor = bool(setting.get("user2factor"))

                pwd_info: dict[str, Any] = {}
                try:
                    raw_pwd = _json(
                        await client.get(f"{origin}/api/bff/v1.2/commons/user_password_info", headers=bearer_headers)
                    ).get("data")
                    if isinstance(raw_pwd, dict):
                        pwd_info = raw_pwd
                except httpx.HTTPError:
                    pass
                if pwd_info.get("needModifyPasswordOfFirstLogin") or pwd_info.get("needModifyPasswordOfPwdExpire"):
                    raise TerminalLoginError(
                        "统一身份认证要求先修改密码，请登录 id.scu.edu.cn 完成修改后重试。",
                        reason="password_change_required",
                    )

                if has_user_2factor and not save_ok:
                    await _complete_idaas_two_factor(
                        client,
                        origin=origin,
                        access_token=access_token,
                        enterprise_id=enterprise_id,
                        app_key=app_key,
                        api_headers=api_headers,
                        interactive=interactive,
                        app_target=False,
                    )
                    completed_user_2fa = True
                    completed_any_2fa = True
                    save_ok, _ = await _save_idaas_session(client, origin, access_token, api_headers)
                    ticket, sp_landing, cas_landing, sp_is_2fa, is_app_2fa_target = await _exchange_cas_ticket(
                        client,
                        origin=origin,
                        access_token=access_token,
                        sp_code=sp_code,
                        app_key=app_key,
                        callback_url=callback_url,
                        cas_url=cas_url,
                    )

                if not ticket and sp_is_2fa and (not completed_user_2fa or is_app_2fa_target):
                    await _complete_idaas_two_factor(
                        client,
                        origin=origin,
                        access_token=access_token,
                        enterprise_id=enterprise_id,
                        app_key=app_key,
                        api_headers=api_headers,
                        interactive=interactive,
                        app_target=is_app_2fa_target,
                    )
                    completed_any_2fa = True
                    save_ok, _ = await _save_idaas_session(client, origin, access_token, api_headers)
                    ticket, sp_landing, cas_landing, sp_is_2fa, _ = await _exchange_cas_ticket(
                        client,
                        origin=origin,
                        access_token=access_token,
                        sp_code=sp_code,
                        app_key=app_key,
                        callback_url=callback_url,
                        cas_url=cas_url,
                    )

            if not ticket:
                diag = f"cas->{cas_landing}" if cas_landing else "cas->none"
                if sp_landing and sp_landing != cas_landing:
                    diag += f"; sp_logged->{sp_landing}"
                diag += f"; session_save={save_ok}"
                if sp_is_2fa or has_user_2factor:
                    raise TerminalLoginError(
                        f"统一身份认证未签发 CAS 票据（{diag}）。",
                        reason="two_factor_required" if sp_is_2fa else "ticket_missing",
                    )
                raise ScuAuthRequiredError(
                    f"统一身份认证成功，但未能取得 WebVPN CAS 票据（{diag}）。",
                    reason="ticket_missing",
                )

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
                    _say(f"[scu-litget] 已保存到 {config.config_path}。")
                else:
                    save_error = "config_write_failed"
                    _say("[scu-litget] 配置写入失败，本次未保存。")

            if interactive:
                _say("[scu-litget] 四川大学统一身份认证登录成功。")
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
            if completed_any_2fa:
                result["two_factor"] = True
            if save_error:
                result["credentials_save_error"] = save_error
            return result
        finally:
            resolved.password = ""
            _cleanup_captcha(config)
