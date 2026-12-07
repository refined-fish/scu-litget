"""Stateless Python execution worker managed privately by the Rust `scu-litget` binary.

Responsibilities ONLY (no config/credential/CLI/routing duplication):
1. `ocr`: Offline 4-char SCU login captcha recognition via `ddddocr`.
2. `fetch_text`: Controlled browser navigation (CloakBrowser 0.6.5 + Playwright 1.62.0),
   challenge waiting & desktop interactive `--headed` fallback, and HTML/PDF -> Markdown conversion.
3. `probe_assets`: Probe high-res figure, supplement, and PDF handles without caching binary files.
4. `download_assets`: Download selected handles (or validated PDF) into caller-verified paths.
5. `open_browser`: Visible browser session for manual CARSI binding or verification.
6. `check_browser`: Inspect/install the locked private browser kernel under `CLOAKBROWSER_CACHE_DIR`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

os.environ["CLOAKBROWSER_AUTO_UPDATE"] = "false"

ENGINE_BROWSER_ID = "chromium-146 (engine/0.6.5)"
SCU_ID_HOST = "id.scu.edu.cn"
SCU_SHIB_IDP_HOST = "idp.scu.edu.cn"
WEBVPN_HOST = "webvpn.scu.edu.cn"
CARSI_BOUND_TTL_SEC = 12 * 3600

_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_META_REFRESH_RE = re.compile(
    r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]*content=["'][^"']*url=([^"'>]+)""",
    re.IGNORECASE,
)
_JS_LOCATION_RE = re.compile(
    r"""(?:window\.|document\.|top\.)?location(?:\.href)?\s*(?:=|\.replace\(|\.assign\()\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_JSON_PDF_URL_RE = re.compile(r'"pdfUrl"\s*:\s*"([^"]+)"')

_HARD_ACCESS_BLOCK_MARKERS = (
    "::cloudflare_error_",
    "there was a problem providing the content you requested",
)
_WAF_RESTRICTED_MARKERS = (
    "attention required! | cloudflare",
    "sorry, you have been blocked",
)
_CF_CHALLENGE_TITLE_MARKERS = (
    "just a moment...",
    "just a moment",
    "checking your browser before accessing",
    "verifying you are human",
    "请稍候",
    "正在验证",
)
_CF_CHALLENGE_BODY_MARKERS = (
    "checking your browser before accessing",
    "verifying you are human",
    "enable javascript and cookies to continue",
    "cf-chl-widget",
)
_CF_CHALLENGE_URL_MARKERS = (
    "/cdn-cgi/challenge-platform/",
    "__cf_chl_tk",
    "__cf_chl_rt_tk",
)
_CF_ORIGIN_UNREACHABLE_MARKERS = (
    "无法连接到网站",
    "cannot connect to the website",
    "this website is not available",
    "the origin web server is not reachable",
    "error 521",
    "error 522",
    "error 523",
)
_CF_CHALLENGE_DOM_RE = re.compile(
    r"""\b(?:id|class)\s*=\s*["'][^"']*(?:challenge-form|cf-challenge-running|cf-please-wait|cf-browser-verification|challenge-stage|cf-chl-widget)""",
    re.IGNORECASE,
)
_CF_TURNSTILE_IFRAME_RE = re.compile(
    r"""<iframe\b[^>]*\bsrc\s*=\s*["'][^"']*challenges\.cloudflare\.com""",
    re.IGNORECASE,
)
_INTERACTIVE_GATE_MARKERS = (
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
_SSO_TRANSIT_MARKERS = (
    SCU_SHIB_IDP_HOST,
    SCU_ID_HOST,
    "/action/ssostart",
    "/servlet/wayf.jsp",
    "sp.springer.com",
    "fsso.springer.com",
    "idp.springer.com",
    "auth.elsevier.com",
    "/shibboleth.sso/",
)
_NOISE_SECTION_TITLES = frozenset(
    {
        "cite this article",
        "share this article",
        "rights and permissions",
        "about this article",
        "change history",
        "further reading",
        "article metrics",
        "access options",
        "buy article pdf",
        "associated content",
        "related articles",
        "inline recommendations",
        "similar content being viewed by others",
        "comments",
    }
)
_NOISE_SECTION_RE = re.compile(
    r"^(?:extended\s+data\s+(?:fig|table)\b|supplementary\s+(?:information|data)\s*\(download\b)",
    re.IGNORECASE,
)
_EXT_FIG_LABEL_RE = re.compile(
    r"^((?:Extended\s+Data|Supplementary)\s+Fig(?:ure)?\.?\s*(\d+[A-Za-z]?)|Fig(?:ure)?\.?\s*S(\d+[A-Za-z]?))",
    re.IGNORECASE,
)
_MAIN_FIG_LABEL_RE = re.compile(
    r"^((?:Fig(?:ure)?\.?|Scheme|Chart|图)\s*(\d+[A-Za-z]?)|Graphical\s+Abstract)",
    re.IGNORECASE,
)


class WorkerError(Exception):
    def __init__(
        self,
        error_kind: str,
        message: str,
        *,
        reason: str = "",
        stage: str = "fetch",
        url: str = "",
        challenge_type: str | None = None,
        http_status: int | None = None,
        scu_channel: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.message = message
        self.reason = reason
        self.stage = stage
        self.url = url
        self.challenge_type = challenge_type
        self.http_status = http_status
        self.scu_channel = scu_channel

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": False,
            "error_kind": self.error_kind,
            "message": self.message,
            "reason": self.reason,
            "stage": self.stage,
            "url": self.url,
            "challenge_type": self.challenge_type,
            "http_status": self.http_status,
            "browser": ENGINE_BROWSER_ID,
        }
        if self.scu_channel:
            data["scu_channel"] = self.scu_channel
        return data


# --------------------------------------------------------------------------- 1. Captcha OCR


def handle_ocr(req: dict[str, Any]) -> dict[str, Any]:
    png_b64 = str(req.get("png_b64") or "")
    if not png_b64:
        return {"ok": True, "text": ""}
    try:
        import PIL.Image

        if not hasattr(PIL.Image, "ANTIALIAS") and hasattr(PIL.Image, "Resampling"):
            PIL.Image.ANTIALIAS = PIL.Image.Resampling.LANCZOS  # type: ignore[attr-defined]
        import ddddocr  # type: ignore[import-not-found]

        raw = base64.b64decode(png_b64)
        ocr = ddddocr.DdddOcr(show_ad=False)
        res = str(ocr.classification(raw) or "").strip()
        cleaned = re.sub(r"[^A-Za-z0-9]", "", res)
        if 3 <= len(cleaned) <= 6:
            return {"ok": True, "text": cleaned}
        return {"ok": True, "text": ""}
    except Exception as exc:
        return {"ok": False, "error_kind": "ocr_unavailable", "message": str(exc)}


# --------------------------------------------------------------------------- 2. Kernel Check / Install


def handle_check_browser(req: dict[str, Any]) -> dict[str, Any]:
    browser_dir = str(req.get("browser_dir") or "")
    install = bool(req.get("install", False))
    if browser_dir:
        os.environ["CLOAKBROWSER_CACHE_DIR"] = browser_dir
    os.environ["CLOAKBROWSER_AUTO_UPDATE"] = "false"
    try:
        import cloakbrowser  # type: ignore[import-not-found]
    except Exception as exc:
        return {
            "ok": False,
            "error_kind": "environment_unavailable",
            "message": f"浏览器驱动组件未就绪：{exc}",
        }

    info = cloakbrowser.binary_info() if hasattr(cloakbrowser, "binary_info") else {}
    installed = bool(isinstance(info, dict) and info.get("installed"))
    if not installed and install:
        Path(browser_dir).mkdir(parents=True, exist_ok=True)
        import subprocess

        proc = subprocess.run(
            [sys.executable, "-m", "cloakbrowser", "install"],
            env={**os.environ, "CLOAKBROWSER_CACHE_DIR": browser_dir, "CLOAKBROWSER_AUTO_UPDATE": "false"},
            stdout=sys.stderr,
            stderr=sys.stderr,
            check=False,
        )
        info = cloakbrowser.binary_info() if hasattr(cloakbrowser, "binary_info") else {}
        installed = proc.returncode == 0 and bool(isinstance(info, dict) and info.get("installed"))

    return {
        "ok": True,
        "installed": installed,
        "browser": ENGINE_BROWSER_ID,
        "cache_dir": browser_dir,
    }


# --------------------------------------------------------------------------- 3. Gate Classification & Browser Context


def _title_matches_challenge(title: str) -> bool:
    normalized = " ".join((title or "").lower().split())
    return any(
        normalized == marker or normalized.startswith(marker)
        for marker in _CF_CHALLENGE_TITLE_MARKERS
    )


def _looks_like_challenge_html(low_html: str, low_url: str) -> bool:
    if _CF_CHALLENGE_DOM_RE.search(low_html) or _CF_TURNSTILE_IFRAME_RE.search(low_html):
        return True
    if any(marker in low_url for marker in _CF_CHALLENGE_URL_MARKERS):
        return True
    return any(marker in low_html for marker in _CF_CHALLENGE_BODY_MARKERS)


def classify_page_gate(
    url: str,
    title: str,
    html_text: str,
    *,
    has_article_content: bool = False,
) -> dict[str, str] | None:
    low_url = (url or "").lower()
    low_title = " ".join((title or "").lower().split())
    stripped = _STYLE_RE.sub(" ", html_text or "")
    # Scan the whole document: publisher error pages can place their message far
    # below the first 60 KB (ScienceDirect's 832 KB CPE00001 page is one example).
    low_html = stripped.lower()

    # Publisher pages normally carry Cloudflare's challenge-platform/JSD script
    # as a subresource.  Treat that as a gate only when the document itself has
    # no article body, otherwise healthy article pages are misclassified.
    if not has_article_content:
        if any(marker in low_html for marker in _CF_ORIGIN_UNREACHABLE_MARKERS):
            return {
                "kind": "human_verification_required",
                "challenge_type": "cf_origin_unreachable",
                "message": "Cloudflare 无法连接目标站点源站（WebVPN/CARSI 映射可能不可达），非人工交互验证可解决。",
            }
        if _title_matches_challenge(low_title) or _looks_like_challenge_html(low_html, low_url):
            return {
                "kind": "human_verification_required",
                "challenge_type": "js_interstitial_challenge",
                "message": "目标站点要求完成浏览器访问校验（动态等待门禁）。",
            }
        for marker in _HARD_ACCESS_BLOCK_MARKERS:
            if marker in low_title or marker in low_html or marker in low_url:
                return {
                    "kind": "human_verification_required",
                    "challenge_type": "access_blocked",
                    "message": "目标站点返回硬性访问限制页（非可点击验证；可能是出版商 WAF、订阅或通道限制）。",
                }
        for marker in _WAF_RESTRICTED_MARKERS:
            if marker in low_title or marker in low_html or marker in low_url:
                return {
                    "kind": "human_verification_required",
                    "challenge_type": "waf_access_restricted",
                    "message": "目标站点网关限制了当前访问请求。",
                }
        for marker in _INTERACTIVE_GATE_MARKERS:
            if marker in low_title or marker in low_html:
                return {
                    "kind": "human_verification_required",
                    "challenge_type": "interactive_verification_gate",
                    "message": "目标站点要求完成人工交互验证。",
                }
    else:
        # Even with a body, an explicit Cloudflare block title is authoritative.
        for marker in _WAF_RESTRICTED_MARKERS:
            if marker in low_title:
                return {
                    "kind": "human_verification_required",
                    "challenge_type": "waf_access_restricted",
                    "message": "目标站点网关限制了当前访问请求。",
                }

    host = (urlparse(url).hostname or "").lower()
    if host == WEBVPN_HOST and any(p in low_url for p in ("/auth/", "/login", "?returnurl=")):
        return {
            "kind": "scu_auth_required",
            "challenge_type": "webvpn_login_redirect",
            "message": "四川大学 WebVPN 会话未建立或已过期。",
        }
    if host == SCU_ID_HOST or "https-id-scu-edu-cn" in host:
        if (
            "/login" in low_url
            or "one_time_login" in low_html
            or '"code":"827"' in low_html
            or "browser mismatch" in low_html
        ):
            return {
                "kind": "scu_auth_required",
                "challenge_type": "scu_idaas_login_redirect",
                "message": "四川大学统一身份认证会话需要刷新。",
            }
    return None


_ARTICLE_CONTENT_JS = r"""
() => {
  const meta = !!document.querySelector(
    'meta[name="citation_title"], meta[property="og:type"][content="article"]'
  );
  const selectors = ['article', '#body', 'div.Body', '.c-article-body', 'section.bodymatter', 'main'];
  let best = 0;
  let tag = '';
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const text = (el.innerText || '').trim();
      if (text.length > best) {
        best = text.length;
        tag = sel;
      }
    }
  }
  return { meta, best, tag, body: (document.body && document.body.innerText || '').trim().length };
}
"""


async def _page_has_article_content(page: Any) -> bool:
    try:
        stats = await page.evaluate(_ARTICLE_CONTENT_JS)
    except Exception:
        return False
    if not isinstance(stats, dict):
        return False
    if bool(stats.get("meta")):
        return True
    best = int(stats.get("best") or 0)
    tag = str(stats.get("tag") or "")
    if tag == "main":
        return best >= 2500
    return best >= 1200


async def inspect_gate(page: Any) -> dict[str, str] | None:
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        html_text = await page.content()
    except Exception:
        html_text = ""
    has_content = await _page_has_article_content(page)
    return classify_page_gate(
        page.url or "",
        title,
        html_text,
        has_article_content=has_content,
    )


def _load_cookies_for_seed(storage_state_path: str) -> list[dict[str, Any]]:
    p = Path(storage_state_path)
    if not p.is_file():
        return []
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
        now = time.time()
        out: list[dict[str, Any]] = []
        for c in (state.get("cookies") or []) if isinstance(state, dict) else []:
            if not isinstance(c, dict) or not c.get("name") or not c.get("domain"):
                continue
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and 0 < exp < now:
                continue
            name = str(c["name"])
            domain = str(c["domain"]).strip()
            if name == "webvpn-token" and not domain.startswith("."):
                domain = f".{domain.lower()}"
            same_site = str(c.get("sameSite") or "Lax")
            if same_site not in ("Strict", "Lax", "None"):
                same_site = "Lax"
            clean_cookie: dict[str, Any] = {
                "name": name,
                "value": str(c.get("value") or ""),
                "domain": domain,
                "path": str(c.get("path") or "/"),
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", False)),
                "sameSite": same_site,
            }
            if isinstance(exp, (int, float)) and exp > 0:
                clean_cookie["expires"] = float(exp)
            out.append(clean_cookie)
        return out
    except Exception:
        return []


def _save_storage_state_file(storage_state_path: str, state: dict[str, Any]) -> None:
    if not storage_state_path:
        return
    p = Path(storage_state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".worker.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


@contextlib.asynccontextmanager
async def managed_browser(req: dict[str, Any], *, headed: bool):
    browser_dir = str(req["browser_dir"])
    profile_dir = str(req["profile_dir"])
    storage_state_path = str(req.get("storage_state_path") or "")
    os.environ["CLOAKBROWSER_CACHE_DIR"] = browser_dir
    os.environ["CLOAKBROWSER_AUTO_UPDATE"] = "false"

    try:
        import cloakbrowser  # type: ignore[import-not-found]
    except Exception as exc:
        raise WorkerError(
            "environment_unavailable",
            f"专用浏览器驱动未安装：{exc}",
            stage="browser_init",
        ) from None

    info = cloakbrowser.binary_info() if hasattr(cloakbrowser, "binary_info") else None
    if isinstance(info, dict) and not info.get("installed"):
        raise WorkerError(
            "environment_unavailable",
            "专用浏览器内核尚未安装，请先运行 `scu-litget init`。",
            stage="browser_init",
        )

    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    context = None
    page = None
    try:
        try:
            context = await cloakbrowser.launch_persistent_context_async(
                user_data_dir=profile_dir,
                headless=not headed,
                locale="zh-CN",
                timezone="Asia/Shanghai",
                color_scheme="light",
                viewport={"width": 1440, "height": 900},
                # Challenge-gated publishers score automation by input behavior;
                # keep mouse/keyboard/scroll signals human-like wherever supported.
                humanize=True,
            )
            page = context.pages[0] if context.pages else await context.new_page()
        except Exception as exc:
            raise WorkerError(
                "environment_unavailable",
                f"浏览器内核启动失败（请运行 `scu-litget doctor` 检查系统图形/安全依赖库）：{type(exc).__name__}: {exc}",
                stage="browser_launch",
            ) from None

        cookies = _load_cookies_for_seed(storage_state_path)
        if cookies:
            try:
                await context.add_cookies(cookies)
            except Exception:
                for ck in cookies:
                    with contextlib.suppress(Exception):
                        await context.add_cookies([ck])

        yield context, page
    except WorkerError:
        raise
    except Exception as exc:
        cur_u = ""
        if page is not None:
            with contextlib.suppress(Exception):
                cur_u = page.url or ""
        raise WorkerError(
            "service",
            f"页面导航或执行异常：{type(exc).__name__}: {exc}",
            stage="browser_exec",
            url=cur_u,
        ) from None
    finally:
        if context is not None:
            with contextlib.suppress(Exception):
                state = await context.storage_state()
                _save_storage_state_file(storage_state_path, state)
            with contextlib.suppress(Exception):
                await context.close()


def _is_carsi_bound(carsi_bound_path: str, domain: str) -> bool:
    if not carsi_bound_path or not domain:
        return False
    p = Path(carsi_bound_path)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        ts = float(data.get(domain.lower()) or 0.0)
        return 0 <= (time.time() - ts) < CARSI_BOUND_TTL_SEC
    except Exception:
        return False


def _set_carsi_bound(carsi_bound_path: str, domain: str, bound: bool) -> None:
    if not carsi_bound_path or not domain:
        return
    p = Path(carsi_bound_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, float] = {}
    if p.is_file():
        with contextlib.suppress(Exception):
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = {str(k).lower(): float(v) for k, v in raw.items() if isinstance(v, (int, float))}
    if bound:
        data[domain.lower()] = time.time()
    else:
        data.pop(domain.lower(), None)
    with contextlib.suppress(Exception):
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")


async def _accept_shibboleth_consent(page: Any) -> None:
    host = (urlparse(page.url or "").hostname or "").lower()
    if host != SCU_SHIB_IDP_HOST:
        return
    with contextlib.suppress(Exception):
        if await page.locator("input[name='j_username']").count() > 0:
            return
        btn = page.locator(
            "button[name='_eventId_proceed'], input[type='submit'][name='_eventId_proceed']"
        ).first
        if await btn.count() > 0 and await btn.is_visible():
            await btn.click()


async def _flush_storage_state(page: Any, storage_state_path: str) -> None:
    if not storage_state_path:
        return
    with contextlib.suppress(Exception):
        state = await page.context.storage_state()
        _save_storage_state_file(storage_state_path, state)


async def _try_click_cloudflare_turnstile(page: Any) -> bool:
    """Make one best-effort click on a Cloudflare Turnstile widget, if visible.

    Only the Cloudflare challenge iframe is touched; reCAPTCHA/hCaptcha image
    challenges are intentionally left to the human/--headed path.
    """
    for frame in page.frames:
        try:
            frame_url = (frame.url or "").lower()
        except Exception:
            continue
        if "challenges.cloudflare.com" not in frame_url:
            continue
        for selector in (
            "input[type='checkbox']",
            "[role='checkbox']",
            "#challenge-stage",
            "label[for]",
        ):
            locator = frame.locator(selector).first
            with contextlib.suppress(Exception):
                if await locator.count() == 0 or not await locator.is_visible():
                    continue
                await locator.click(timeout=3500)
                return True
        with contextlib.suppress(Exception):
            body = frame.locator("body").first
            if await body.count() > 0:
                box = await body.bounding_box()
                if box and float(box.get("width") or 0) > 0 and float(box.get("height") or 0) > 0:
                    # Turnstile renders its checkbox in a closed shadow root on the
                    # left edge of the widget; click that hit area, not the center.
                    await page.mouse.click(
                        float(box["x"]) + min(24.0, float(box["width"]) * 0.1),
                        float(box["y"]) + float(box["height"]) / 2,
                    )
                    return True
    return False


async def wait_or_raise_gate(
    page: Any,
    *,
    headed: bool,
    challenge_wait_sec: float,
    http_status: int | None,
    stage: str,
    storage_state_path: str = "",
) -> None:
    gate = await inspect_gate(page)
    if not gate:
        return

    def _raise_if_hard_block(current: dict[str, str]) -> None:
        # These are not clickable human challenges: the WAF/Elsevier page is a
        # hard block and the Cloudflare origin-unreachable page indicates the
        # upstream (often the WebVPN mapping) cannot be reached.  Fail fast with
        # a service diagnostic instead of waiting for a window that cannot help.
        if current["challenge_type"] not in ("access_blocked", "cf_origin_unreachable"):
            return
        raise WorkerError(
            "service",
            current["message"],
            reason=current["challenge_type"],
            stage=stage,
            url=page.url or "",
            challenge_type=current["challenge_type"],
            http_status=http_status,
        )

    _raise_if_hard_block(gate)

    if (
        gate["kind"] == "human_verification_required"
        and gate["challenge_type"] == "js_interstitial_challenge"
        and challenge_wait_sec > 0
    ):
        deadline = asyncio.get_running_loop().time() + challenge_wait_sec
        clicked = False
        click_attempts = 0
        while asyncio.get_running_loop().time() < deadline:
            if not clicked and click_attempts < 4:
                click_attempts += 1
                clicked = await _try_click_cloudflare_turnstile(page)
                if clicked:
                    print(
                        "[scu-litget] 检测到目标站点的访问校验，已尝试完成一次交互，等待页面恢复...",
                        file=sys.stderr,
                        flush=True,
                    )
            await asyncio.sleep(1.5)
            gate = await inspect_gate(page)
            if not gate:
                await _flush_storage_state(page, storage_state_path)
                return
            _raise_if_hard_block(gate)
            if gate["kind"] != "human_verification_required":
                break

    if headed and gate["kind"] == "human_verification_required":
        print(
            "[scu-litget] 请在弹出的浏览器窗口中完成目标站点的访问验证，验证通过后程序将自动继续...",
            file=sys.stderr,
            flush=True,
        )
        deadline = asyncio.get_running_loop().time() + 120.0
        clicked = False
        click_attempts = 0
        while asyncio.get_running_loop().time() < deadline:
            if not clicked and click_attempts < 4:
                click_attempts += 1
                clicked = await _try_click_cloudflare_turnstile(page)
            await asyncio.sleep(1.5)
            gate = await inspect_gate(page)
            if not gate:
                await _flush_storage_state(page, storage_state_path)
                return
            _raise_if_hard_block(gate)

    if gate["kind"] == "scu_auth_required":
        raise WorkerError(
            "scu_auth_required",
            gate["message"],
            reason=gate["challenge_type"],
            stage=stage,
            url=page.url or "",
            challenge_type=gate["challenge_type"],
            http_status=http_status,
        )
    raise WorkerError(
        "human_verification_required",
        gate["message"],
        reason=gate["challenge_type"],
        stage=stage,
        url=page.url or "",
        challenge_type=gate["challenge_type"],
        http_status=http_status,
    )


async def _safe_page_content(page: Any, attempts: int = 5) -> str:
    """Read page HTML without failing during a post-SSO navigation handoff."""
    for _ in range(attempts):
        try:
            return await page.content()
        except Exception:
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(800)
    return ""


async def _safe_goto(page: Any, url: str, timeout_ms: int) -> int | None:
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        return getattr(resp, "status", None) if resp else None
    except Exception as exc:
        msg = str(exc)
        if "interrupted by another navigation" in msg or "ERR_ABORTED" in msg:
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
            return None
        raise


async def navigate_target(
    page: Any,
    req: dict[str, Any],
    *,
    headed: bool,
    force_carsi: bool = False,
) -> tuple[str, int | None, bool]:
    target_url = str(req["target_url"])
    wayfless_url = str(req.get("carsi_wayfless_url") or "")
    channel = str(req.get("scu_channel") or "webvpn")
    carsi_bound_path = str(req.get("carsi_bound_path") or "")
    timeout_ms = int(float(req.get("timeout_sec") or 35.0) * 1000)
    wait_sec = float(req.get("challenge_wait_sec") or 30.0)
    storage_state_path = str(req.get("storage_state_path") or "")
    target_host = (urlparse(target_url).hostname or "").lower()

    if channel == "carsi" and wayfless_url:
        prebound = _is_carsi_bound(carsi_bound_path, target_host)
        if force_carsi or not prebound:
            status = await _safe_goto(page, wayfless_url, timeout_ms)
            stalled_id = 0
            for _ in range(12):
                await page.wait_for_timeout(1200)
                cur = page.url or ""
                cur_host = (urlparse(cur).hostname or "").lower()
                if cur_host == SCU_SHIB_IDP_HOST:
                    await _accept_shibboleth_consent(page)
                    continue
                if cur_host == SCU_ID_HOST:
                    stalled_id += 1
                    if stalled_id >= 4:
                        await wait_or_raise_gate(
                            page,
                            headed=headed,
                            challenge_wait_sec=wait_sec,
                            http_status=status,
                            stage="carsi_sso",
                            storage_state_path=storage_state_path,
                        )
                        break
                    continue
                if not any(m in cur.lower() for m in _SSO_TRANSIT_MARKERS):
                    break
                await wait_or_raise_gate(
                    page,
                    headed=headed,
                    challenge_wait_sec=wait_sec,
                    http_status=status,
                    stage="carsi_sso",
                    storage_state_path=storage_state_path,
                )
            await wait_or_raise_gate(
                page,
                headed=headed,
                challenge_wait_sec=wait_sec,
                http_status=status,
                stage="carsi_landing",
                storage_state_path=storage_state_path,
            )
            await page.wait_for_timeout(800)
            cur_parsed = urlparse(page.url or "")
            tgt_parsed = urlparse(target_url)
            if tgt_parsed.hostname and (
                (cur_parsed.hostname or "").lower() != tgt_parsed.hostname.lower()
                or (tgt_parsed.path not in ("", "/") and cur_parsed.path in ("", "/"))
            ):
                s2 = await _safe_goto(page, target_url, timeout_ms)
                status = s2 if s2 is not None else status
                await page.wait_for_timeout(1200)
                await wait_or_raise_gate(
                    page,
                    headed=headed,
                    challenge_wait_sec=wait_sec,
                    http_status=status,
                    stage="article_navigate",
                    storage_state_path=storage_state_path,
                )
            if target_host and not any(m in (page.url or "").lower() for m in _SSO_TRANSIT_MARKERS):
                _set_carsi_bound(carsi_bound_path, target_host, True)
            return target_url, status, False

        status = await _safe_goto(page, target_url, timeout_ms)
        await page.wait_for_timeout(1400)
        await wait_or_raise_gate(
            page,
            headed=headed,
            challenge_wait_sec=wait_sec,
            http_status=status,
            stage="article_navigate",
            storage_state_path=storage_state_path,
        )
        return target_url, status, True

    status = await _safe_goto(page, target_url, timeout_ms)
    await page.wait_for_timeout(1400)
    await wait_or_raise_gate(
        page,
        headed=headed,
        challenge_wait_sec=wait_sec,
        http_status=status,
        stage="article_navigate",
        storage_state_path=storage_state_path,
    )
    return target_url, status, False


async def run_with_headed_fallback(req: dict[str, Any], coro_fn):
    """Execute a browser task; on a headless human-verification gate, attempt one
    visible headed run. Whether a window can actually be created is decided by the
    launch itself, not by TTY/desktop heuristics; if the launch fails, fail fast
    instead of blocking on a window that does not exist."""
    headed = bool(req.get("headed", False))
    can_fallback = bool(req.get("can_fallback_headed", False))
    try:
        return await coro_fn(headed)
    except WorkerError as err:
        if not headed and can_fallback and err.error_kind == "human_verification_required":
            print(
                f"[scu-litget] 无头验证未自动通过（{err.challenge_type}），正在尝试拉起可视窗口供人工完成验证...",
                file=sys.stderr,
                flush=True,
            )
            try:
                return await coro_fn(True)
            except WorkerError as headed_err:
                if (
                    headed_err.error_kind == "environment_unavailable"
                    and headed_err.stage == "browser_launch"
                ):
                    raise WorkerError(
                        "human_verification_required",
                        "目标站点要求人工访问验证，但当前运行环境无法拉起可视化窗口，已快速失败。",
                        reason="gui_unavailable",
                        stage=err.stage,
                        url=err.url,
                        challenge_type=err.challenge_type,
                        http_status=err.http_status,
                        scu_channel=err.scu_channel,
                    ) from None
                raise
        raise


# --------------------------------------------------------------------------- 4. PDF & HTML Extraction Helpers


def validate_pdf_bytes(data: bytes) -> tuple[bool, int]:
    if not data or len(data) < 512 or b"%PDF-" not in data[:1024]:
        return False, 0
    try:
        import pymupdf

        pymupdf.set_messages(pylogging=True)
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            pages = int(doc.page_count)
            return (pages >= 1), pages
    except Exception:
        return False, 0


def validate_pdf_file(path: Path) -> tuple[bool, int]:
    if not path.is_file():
        return False, 0
    try:
        return validate_pdf_bytes(path.read_bytes())
    except OSError:
        return False, 0


def _unique_http_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _candidate_pdf_urls(page_url: str, html_text: str, doi: str, pii: str) -> list[str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "lxml")
    candidates: list[str] = []
    for tag in soup.find_all("meta", attrs={"name": re.compile(r"^citation_pdf_url$", re.IGNORECASE)}):
        if tag.get("content"):
            candidates.append(urljoin(page_url, str(tag["content"]).strip()))

    parsed = urlparse(page_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    low_url = page_url.lower()

    eff_pii = pii
    if not eff_pii and "sciencedirect" in low_url:
        m = re.search(r"/pii/([A-Z0-9]+)", page_url, re.IGNORECASE)
        if m:
            eff_pii = m.group(1)
    if eff_pii and ("sciencedirect" in low_url or pii):
        candidates.append(f"{origin}/science/article/pii/{eff_pii}/pdfft?isDTMRedir=true&download=true")
        candidates.append(f"{origin}/science/article/pii/{eff_pii}/pdf")

    if doi:
        q_doi = quote(doi, safe="/")
        if doi.lower().startswith(("10.1038/", "10.1007/")) and ".webvpn.scu.edu.cn" in low_url:
            candidates.append(f"https://https-link-springer-com-443.webvpn.scu.edu.cn/content/pdf/{q_doi}.pdf")
        if "springer" in low_url:
            candidates.append(f"{origin}/content/pdf/{q_doi}.pdf")
        if "wiley" in low_url:
            candidates.append(f"{origin}/doi/pdfdirect/{q_doi}?download=true")
        if any(h in low_url for h in ("tandfonline", "sagepub", "science.org", "pnas.org")):
            candidates.append(f"{origin}/doi/pdf/{q_doi}?download=true")
        if "pubs.acs.org" in low_url or "pubs-acs-org" in low_url:
            candidates.append(f"{origin}/doi/pdf/{q_doi}")

    if "nature.com" in low_url or "nature-com" in low_url:
        art_m = re.search(r"(/articles/[A-Za-z0-9._-]+)", parsed.path)
        if art_m:
            candidates.append(f"{origin}{art_m.group(1)}.pdf")
    if "arxiv.org" in low_url:
        arx_m = re.search(r"/(?:abs|html)/([^?#]+?)/?$", parsed.path, re.IGNORECASE)
        if arx_m:
            candidates.append(f"https://arxiv.org/pdf/{arx_m.group(1)}.pdf")

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True).lower()
        low_href = href.lower()
        if any(tok in low_href for tok in ("pdfft", "pdfdirect", "/content/pdf/", ".pdf")) or (
            "pdf" in txt and any(w in txt for w in ("download", "view", "下载"))
        ):
            candidates.append(urljoin(page_url, href))

    return _unique_http_urls(candidates)


def _html_redirect_hops(page_url: str, html_text: str) -> list[str]:
    from bs4 import BeautifulSoup

    head = html_text[:200000]
    out = [urljoin(page_url, m.group(1).strip()) for m in _META_REFRESH_RE.finditer(head)]
    out += [urljoin(page_url, m.group(1).strip()) for m in _JS_LOCATION_RE.finditer(head)]
    out += [urljoin(page_url, m.group(1).replace("\\/", "/").strip()) for m in _JSON_PDF_URL_RE.finditer(head)]
    soup = BeautifulSoup(head, "lxml")
    for tag, attr in (("iframe", "src"), ("embed", "src"), ("object", "data")):
        for el in soup.find_all(tag):
            if el.get(attr):
                out.append(urljoin(page_url, str(el[attr]).strip()))
    return _unique_http_urls(out)


async def _fetch_pdf_in_session(
    context: Any,
    page: Any,
    req: dict[str, Any],
    dest_path: Path,
    *,
    headed: bool,
    captured: list[tuple[str, bytes]],
    last_status: int | None,
) -> dict[str, Any] | None:
    timeout_ms = int(float(req.get("timeout_sec") or 35.0) * 1000)
    wait_sec = float(req.get("challenge_wait_sec") or 30.0)
    storage_state_path = str(req.get("storage_state_path") or "")
    channel = str(req.get("scu_channel") or "webvpn")
    doi = str(req.get("doi") or "")
    pii = str(req.get("pii") or "")

    def _save_pdf(data: bytes, url: str, tag: str, pages: int) -> dict[str, Any]:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(data)
        return {
            "pdf_path": str(dest_path.resolve()),
            "url": url,
            "page_count": pages,
            "size_bytes": len(data),
            "source": f"scu_{channel}_{tag}",
        }

    if captured:
        u, b = captured[-1]
        ok, pg = validate_pdf_bytes(b)
        if ok:
            return _save_pdf(b, u, "intercept", pg)

    pdf_urls = _candidate_pdf_urls(page.url, await _safe_page_content(page), doi, pii)
    for pdf_url in pdf_urls:
        with contextlib.suppress(Exception):
            r = await context.request.get(
                pdf_url,
                headers={"Referer": page.url, "Accept": "application/pdf,*/*;q=0.8"},
                timeout=timeout_ms,
            )
            last_status = r.status
            if r.status == 200:
                body = await r.body()
                ok, pg = validate_pdf_bytes(body)
                if ok:
                    return _save_pdf(body, r.url, "request", pg)
                ctype = (r.headers.get("content-type") or "").lower()
                if "html" in ctype:
                    for hop in _html_redirect_hops(r.url, body.decode("utf-8", errors="replace"))[:4]:
                        hr = await context.request.get(
                            hop,
                            headers={"Referer": r.url, "Accept": "application/pdf,*/*;q=0.8"},
                            timeout=timeout_ms,
                        )
                        if hr.status == 200:
                            hb = await hr.body()
                            hok, hpg = validate_pdf_bytes(hb)
                            if hok:
                                return _save_pdf(hb, hr.url, "request_hop", hpg)

    selectors = [
        "a[href*='pdfft']",
        "a[href*='pdfdirect']",
        "a[data-track-action='download pdf']",
        "a[aria-label*='PDF' i]",
        "a:has-text('View PDF')",
        "a:has-text('Download PDF')",
        "a:has-text('PDF下载')",
        "#pdfDown",
    ]
    for sel in selectors:
        loc = page.locator(sel).first
        with contextlib.suppress(Exception):
            if await loc.count() == 0 or not await loc.is_visible():
                continue
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            async with page.expect_download(timeout=min(timeout_ms, 20000)) as dl_info:
                await loc.click()
            dl = await dl_info.value
            await dl.save_as(str(dest_path))
            ok, pg = validate_pdf_file(dest_path)
            if ok:
                return {
                    "pdf_path": str(dest_path.resolve()),
                    "url": dl.url,
                    "page_count": pg,
                    "size_bytes": dest_path.stat().st_size,
                    "source": f"scu_{channel}_download",
                }
            dest_path.unlink(missing_ok=True)

    for pdf_url in pdf_urls[:3]:
        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            async with page.expect_download(timeout=min(timeout_ms, 15000)) as dl_info:
                sr = await page.goto(pdf_url, wait_until="commit", timeout=min(timeout_ms, 15000))
                if sr and getattr(sr, "status", None):
                    last_status = sr.status
            dl = await dl_info.value
            await dl.save_as(str(dest_path))
            ok, pg = validate_pdf_file(dest_path)
            if ok:
                return {
                    "pdf_path": str(dest_path.resolve()),
                    "url": dl.url,
                    "page_count": pg,
                    "size_bytes": dest_path.stat().st_size,
                    "source": f"scu_{channel}_nav_download",
                }
            dest_path.unlink(missing_ok=True)
        except Exception:
            await wait_or_raise_gate(
                page,
                headed=headed,
                challenge_wait_sec=wait_sec,
                http_status=last_status,
                stage="pdf_navigate",
                storage_state_path=storage_state_path,
            )
            if captured:
                u, b = captured[-1]
                ok, pg = validate_pdf_bytes(b)
                if ok:
                    return _save_pdf(b, u, "nav_intercept", pg)
    return None


def _extract_html_sections(html_text: str) -> list[tuple[int, str, str]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "lxml")
    container = (
        soup.select_one("#body")
        or soup.select_one("div.Body")
        or soup.select_one("div.c-article-body")
        or soup.select_one("section.bodymatter")
        or soup.select_one("article")
        or soup.select_one("main")
    )
    if container is None:
        return []

    ui_chrome_re = re.compile(
        r"(?:^|[\s_-])(?:nav|menu|toolbar|breadcrumb|share|social|author-list|affil|metric|toc|outline)(?:$|[\s_-])",
        re.IGNORECASE,
    )

    def _in_ui_chrome(node: Any) -> bool:
        cur = node.parent
        while cur is not None and cur is not container:
            cls = " ".join(cur.get("class") or []) if hasattr(cur, "get") else ""
            eid = str(cur.get("id") or "") if hasattr(cur, "get") else ""
            if ui_chrome_re.search(cls) or ui_chrome_re.search(eid):
                return True
            cur = getattr(cur, "parent", None)
        return False

    def _is_para_div(tag: Any) -> bool:
        if getattr(tag, "name", None) != "div":
            return False
        if str(tag.get("role") or "").lower() == "paragraph":
            return True
        # ScienceDirect renders body paragraphs as <div id="p0030"> inside
        # <section> elements rather than <p> or role=paragraph.
        return bool(re.fullmatch(r"p\d+", str(tag.get("id") or "")))

    raw_blocks: list[tuple[int, str, list[str]]] = []
    for el in container.find_all(
        lambda t: getattr(t, "name", None) in ("h2", "h3", "h4", "p", "pre", "li") or _is_para_div(t)
    ):
        if el.find_parent(["figure", "table", "aside", "nav", "header", "footer"]):
            continue
        if _in_ui_chrome(el):
            continue
        if el.name in ("h2", "h3", "h4"):
            t = " ".join(el.get_text(" ", strip=True).split())
            if t:
                lvl = 2 if el.name == "h2" else (3 if el.name == "h3" else 4)
                raw_blocks.append((lvl, t, []))
        elif el.name == "pre":
            if el.find_parent("pre"):
                continue
            code_txt = el.get_text("\n", strip=True)
            if code_txt and raw_blocks:
                raw_blocks[-1][2].append(f"```\n{code_txt}\n```")
        elif el.name == "li":
            if el.find_parent("li") or not raw_blocks:
                continue
            txt = " ".join(el.get_text(" ", strip=True).split())
            if len(txt) >= 12:
                raw_blocks[-1][2].append(f"- {txt}")
        elif el.name == "p" or _is_para_div(el):
            if el.find_parent(["li", "pre"]) or el.find_parent(_is_para_div):
                continue
            txt = " ".join(el.get_text(" ", strip=True).split())
            if not txt:
                continue
            if not raw_blocks:
                if len(txt) >= 30:
                    raw_blocks.append((2, "Full Text", [txt]))
            else:
                raw_blocks[-1][2].append(txt)

    def _is_noise(title: str) -> bool:
        norm = " ".join(title.lower().split())
        return norm in _NOISE_SECTION_TITLES or bool(_NOISE_SECTION_RE.match(norm))

    sections: list[tuple[int, str, str]] = []
    for idx, (lvl, title, paras) in enumerate(raw_blocks):
        if _is_noise(title):
            continue
        if paras:
            sections.append((lvl, title, "\n\n".join(paras)))
            continue
        for nlvl, ntitle, nparas in raw_blocks[idx + 1 :]:
            if nlvl <= lvl:
                break
            if nparas and not _is_noise(ntitle):
                sections.append((lvl, title, ""))
                break

    if sum(len(b) for _, _, b in sections) < 1800:
        return []
    return sections


def _pdf_to_markdown(pdf_path: Path) -> tuple[str, int]:
    import pymupdf
    import pymupdf4llm

    pymupdf.set_messages(pylogging=True)
    blocks: list[str] = []
    total_pages = 0
    with contextlib.suppress(Exception):
        chunks = pymupdf4llm.to_markdown(str(pdf_path), page_chunks=True)
        if isinstance(chunks, list) and chunks:
            total_pages = len(chunks)
            for idx, ch in enumerate(chunks, start=1):
                txt = (ch.get("text") or "").strip() if isinstance(ch, dict) else str(ch).strip()
                if txt:
                    blocks.append(f"<!-- Page {idx} -->\n\n{txt}")
    if not blocks:
        with pymupdf.open(str(pdf_path)) as doc:
            total_pages = int(doc.page_count)
            for idx, pg in enumerate(doc, start=1):
                txt = pg.get_text("text").strip()
                if txt:
                    blocks.append(f"## Page {idx}\n\n{txt}")
    return "\n\n".join(blocks).strip(), total_pages


# --------------------------------------------------------------------------- 5. Actions: fetch_text / probe_assets / download_assets / open_browser

_CARSI_FALLBACK_REASONS = frozenset(
    {
        "access_blocked",
        "cf_origin_unreachable",
        "waf_access_restricted",
        "js_interstitial_challenge",
        "interactive_verification_gate",
    }
)


def _carsi_fallback_req(req: dict[str, Any]) -> dict[str, Any] | None:
    """Build a direct-publisher CARSI request from a WebVPN request, if possible."""
    if str(req.get("scu_channel") or "") != "webvpn":
        return None
    wayfless = str(req.get("carsi_wayfless_url") or "")
    direct_target = str(req.get("carsi_target_url") or "")
    if not wayfless or not direct_target:
        return None
    fallback = dict(req)
    fallback["scu_channel"] = "carsi"
    fallback["target_url"] = direct_target
    return fallback


def _mark_error_channel(err: WorkerError, channel: str) -> None:
    if not err.scu_channel:
        err.scu_channel = channel


def _should_try_carsi_fallback(err: WorkerError) -> bool:
    if err.challenge_type in _CARSI_FALLBACK_REASONS:
        return True
    if err.error_kind != "service":
        return False
    # Some WebVPN routes surface a bare anti-bot/access status (e.g. IEEE
    # returns 418) without a recognized challenge marker.
    if err.http_status in (401, 403, 418, 429):
        return True
    # Navigation timeouts or pages that loaded but yielded no article/PDF are
    # also worth one alternate-channel attempt.
    return err.stage in ("browser_exec", "text_extract", "probe_assets")


async def _run_with_channel_fallback(req: dict[str, Any], attempt):
    """Run via the planned channel; retry once via CARSI on a hard WebVPN block.

    `attempt(headed, active_req)` is the action body. CARSI fallback is only
    possible when the caller supplied both `carsi_wayfless_url` and
    `carsi_target_url`; otherwise the original error is propagated unchanged.
    """

    async def _attempt_with_channel(headed: bool, active_req: dict[str, Any]):
        try:
            return await attempt(headed, active_req)
        except WorkerError as err:
            _mark_error_channel(err, str(active_req.get("scu_channel") or "webvpn"))
            raise

    try:
        return await run_with_headed_fallback(
            req, lambda headed: _attempt_with_channel(headed, req)
        )
    except WorkerError as err:
        fallback_req = _carsi_fallback_req(req)
        if fallback_req is None or not _should_try_carsi_fallback(err):
            raise
        reason = err.challenge_type or f"HTTP {err.http_status}"
        print(
            f"[scu-litget] WebVPN 通道返回 {reason}，正在自动尝试 CARSI 回退...",
            file=sys.stderr,
            flush=True,
        )
        return await run_with_headed_fallback(
            fallback_req,
            lambda headed: _attempt_with_channel(headed, fallback_req),
        )


async def handle_fetch_text(req: dict[str, Any]) -> dict[str, Any]:
    doc_title = str(req.get("title") or "Article")
    abstract = str(req.get("abstract") or "")
    carsi_bound_path = str(req.get("carsi_bound_path") or "")
    tmp_pdf = Path(str(req["profile_dir"])).parent / f".tmp_extract_{os.getpid()}.pdf"

    async def _attempt(headed: bool, active_req: dict[str, Any]) -> dict[str, Any]:
        channel = str(active_req.get("scu_channel") or "webvpn")
        captured: list[tuple[str, bytes]] = []

        async def _on_resp(resp: Any) -> None:
            with contextlib.suppress(Exception):
                ct = (resp.headers.get("content-type") or "").lower()
                if resp.status == 200 and ("application/pdf" in ct or resp.url.lower().endswith(".pdf")):
                    b = await resp.body()
                    if validate_pdf_bytes(b)[0]:
                        captured.append((resp.url, b))

        try:
            async with managed_browser(active_req, headed=headed) as (context, page):
                page.on("response", _on_resp)
                target_url, status, used_prebound = await navigate_target(
                    page, active_req, headed=headed
                )
                html_text = await _safe_page_content(page)
                sections = _extract_article_html_sections_safe(html_text)
                if not sections:
                    with contextlib.suppress(Exception):
                        await page.evaluate(
                            "window.scrollTo(0, Math.min((document.body && document.body.scrollHeight) || 2400, 2400))"
                        )
                    await page.wait_for_timeout(2500)
                    html_text = await _safe_page_content(page)
                    sections = _extract_article_html_sections_safe(html_text)
                if used_prebound and not sections:
                    _set_carsi_bound(carsi_bound_path, urlparse(target_url).hostname or "", False)
                    _, status, _ = await navigate_target(
                        page, active_req, headed=headed, force_carsi=True
                    )
                    html_text = await _safe_page_content(page)
                    sections = _extract_article_html_sections_safe(html_text)

                if sections:
                    if abstract and not any(t.strip().lower() == "abstract" for _, t, _ in sections):
                        sections.insert(0, (2, "Abstract", abstract))
                    md_lines = [f"# {doc_title}", ""]
                    for lvl, stitle, sbody in sections:
                        md_lines.append(f"{'#' * max(2, min(4, lvl))} {stitle}")
                        md_lines.append("")
                        if sbody:
                            md_lines.append(sbody)
                            md_lines.append("")
                    return {
                        "ok": True,
                        "markdown": "\n".join(md_lines).strip(),
                        "source": f"scu_{channel}_html",
                        "page_count": 0,
                        "url": page.url or target_url,
                    }

                # Fallback to PDF extraction within the same browser session; temporary PDF is deleted immediately.
                pdf_res = await _fetch_pdf_in_session(
                    context,
                    page,
                    active_req,
                    tmp_pdf,
                    headed=headed,
                    captured=captured,
                    last_status=status,
                )
                if pdf_res is None:
                    raise WorkerError(
                        "service",
                        f"未能从目标页面提取完整网页正文或可下载的 PDF（HTTP {status}）。",
                        stage="text_extract",
                        url=page.url or target_url,
                        http_status=status,
                    )
                raw_md, pages = _pdf_to_markdown(tmp_pdf)
                if len(raw_md.strip()) < 200:
                    raise WorkerError(
                        "service",
                        "PDF 已获取但未提取出有效文本内容（可能为纯扫描图像文档）。",
                        stage="pdf_markdown",
                        url=pdf_res.get("url") or page.url or target_url,
                        http_status=status,
                    )
                return {
                    "ok": True,
                    "markdown": raw_md,
                    "source": f"{pdf_res['source']}+pdf_markdown",
                    "page_count": pages,
                    "url": pdf_res.get("url") or page.url or target_url,
                }
        finally:
            with contextlib.suppress(OSError):
                tmp_pdf.unlink(missing_ok=True)

    return await _run_with_channel_fallback(req, _attempt)


def _extract_article_html_sections_safe(html_text: str) -> list[tuple[int, str, str]]:
    try:
        return _extract_html_sections(html_text)
    except Exception:
        return []


def _upgrade_image_url(url: str) -> str:
    low = url.lower()
    if "sciencedirect" in low or "ars.els-cdn.com" in low:
        if re.search(r"-(gr\d+|fx\d+)(?:_sml)?\.(jpg|jpeg|png)$", url, re.IGNORECASE):
            return re.sub(
                r"-(gr\d+|fx\d+)(?:_sml)?\.(jpg|jpeg|png)$",
                r"-\1_lrg.\2",
                url,
                flags=re.IGNORECASE,
            )
    if "media.springernature.com" in low:
        return re.sub(r"/(?:lw\d+|m685|w\d+)/", "/full/", url)
    return url


def _unique_handle(candidate: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9-]+", "-", candidate.strip().lower()).strip("-") or "asset"
    if base not in used:
        used.add(base)
        return base
    idx = 2
    while f"{base}-{idx}" in used:
        idx += 1
    uid = f"{base}-{idx}"
    used.add(uid)
    return uid


def _extract_asset_handles(page_url: str, html_text: str, doi: str, pii: str, source_tag: str) -> list[dict[str, Any]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "lxml")
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    used_ids: set[str] = set()

    pdf_cands = _candidate_pdf_urls(page_url, html_text, doi, pii)
    if pdf_cands:
        used_ids.add("pdf-main")
        items.append(
            {
                "id": "pdf-main",
                "kind": "pdf",
                "name": "article.pdf",
                "label": "Article PDF",
                "caption": "Publisher full-text PDF",
                "url": pdf_cands[0],
                "source": source_tag,
            }
        )

    fig_idx = 0
    for fig in soup.find_all("figure"):
        img = fig.find("img")
        if not img:
            continue
        raw_src = img.get("data-lg-src") or img.get("data-src") or img.get("src")
        if not raw_src or str(raw_src).startswith("data:"):
            continue
        full_url = _upgrade_image_url(urljoin(page_url, str(raw_src).strip()))
        url_name = Path(urlparse(full_url).path).name
        key = ("figure", url_name or full_url)
        if key in seen:
            continue
        seen.add(key)

        fig_idx += 1
        cap_el = fig.find("figcaption")
        caption = " ".join(cap_el.get_text(" ", strip=True).split()) if cap_el else str(img.get("alt") or "").strip()
        m_ext = _EXT_FIG_LABEL_RE.match(caption)
        m_main = _MAIN_FIG_LABEL_RE.match(caption)
        if m_ext:
            label = " ".join(m_ext.group(1).split())
            num = (m_ext.group(2) or m_ext.group(3) or str(fig_idx)).lower()
            base_id = f"ext-fig-{num}"
        elif m_main:
            label = " ".join(m_main.group(1).split())
            if label.lower().startswith("graphical"):
                base_id, label = "fig-ga", "Graphical Abstract"
            else:
                num = (m_main.group(2) or str(fig_idx)).lower()
                prefix = "scheme" if label.lower().startswith("scheme") else "chart" if label.lower().startswith("chart") else "fig"
                base_id = f"{prefix}-{num}"
        else:
            base_id, label = f"fig-{fig_idx}", f"Figure {fig_idx}"

        items.append(
            {
                "id": _unique_handle(base_id, used_ids),
                "kind": "figure",
                "name": url_name or f"figure_{fig_idx}.jpg",
                "label": label,
                "caption": caption,
                "url": full_url,
                "source": source_tag,
            }
        )

    sup_idx = 0
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        low_href = href.lower()
        txt = " ".join(a.get_text(" ", strip=True).split())
        low_txt = txt.lower()
        is_supp = any(tok in low_href for tok in ("mmc", "moesm", "suppl", "supinfo", "esm")) or any(
            tok in low_txt for tok in ("supplementary", "supporting information", "appendix", "mmc", "source data")
        )
        if not is_supp or any(bad in low_href for bad in ("javascript:", "#")):
            continue
        full_url = urljoin(page_url, href)
        url_name = Path(urlparse(full_url).path).name
        if not url_name or not re.search(r"\.[a-z0-9]{2,5}$", url_name, re.IGNORECASE):
            continue
        key = ("supplement", url_name)
        if key in seen:
            continue
        seen.add(key)
        sup_idx += 1
        items.append(
            {
                "id": _unique_handle(f"supp-{sup_idx}", used_ids),
                "kind": "supplement",
                "name": url_name,
                "label": f"Supplement {sup_idx}",
                "caption": txt,
                "url": full_url,
                "source": source_tag,
            }
        )
    return items


async def handle_probe_assets(req: dict[str, Any]) -> dict[str, Any]:
    doi = str(req.get("doi") or "")
    pii = str(req.get("pii") or "")

    async def _attempt(headed: bool, active_req: dict[str, Any]) -> dict[str, Any]:
        channel = str(active_req.get("scu_channel") or "webvpn")
        async with managed_browser(active_req, headed=headed) as (_, page):
            target_url, status, _ = await navigate_target(
                page, active_req, headed=headed
            )
            if status and status >= 400:
                raise WorkerError(
                    "service",
                    f"访问目标文献页面返回 HTTP {status}。",
                    stage="probe_assets",
                    url=page.url or target_url,
                    http_status=status,
                )
            html_text = await _safe_page_content(page)
            assets = _extract_asset_handles(
                page.url, html_text, doi, pii, f"scu_{channel}_html"
            )
            return {
                "ok": True,
                "referer_url": page.url or target_url,
                "assets": assets,
            }

    return await _run_with_channel_fallback(req, _attempt)


async def handle_download_assets(req: dict[str, Any]) -> dict[str, Any]:
    targets: list[dict[str, Any]] = list(req.get("targets") or [])
    referer_url = str(req.get("referer_url") or "")
    timeout_ms = int(float(req.get("timeout_sec") or 35.0) * 1000)
    pdf_only = all(not str(t.get("url") or "") for t in targets)

    async def _attempt(headed: bool, active_req: dict[str, Any]) -> dict[str, Any]:
        captured: list[tuple[str, bytes]] = []

        async def _on_resp(resp: Any) -> None:
            with contextlib.suppress(Exception):
                ct = (resp.headers.get("content-type") or "").lower()
                if resp.status == 200 and ("application/pdf" in ct or resp.url.lower().endswith(".pdf")):
                    b = await resp.body()
                    if validate_pdf_bytes(b)[0]:
                        captured.append((resp.url, b))

        downloaded: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        last_status: int | None = None

        async with managed_browser(active_req, headed=headed) as (context, page):
            page.on("response", _on_resp)
            _, last_status, used_prebound = await navigate_target(
                page, active_req, headed=headed
            )
            active_referer = page.url or referer_url

            for t in targets:
                kind = str(t.get("kind") or "")
                dest = Path(str(t["dest_path"]))
                if kind == "pdf":
                    pdf_res = await _fetch_pdf_in_session(
                        context,
                        page,
                        active_req,
                        dest,
                        headed=headed,
                        captured=captured,
                        last_status=last_status,
                    )
                    if pdf_res is None and used_prebound:
                        _set_carsi_bound(
                            str(active_req.get("carsi_bound_path") or ""),
                            urlparse(str(active_req.get("target_url") or "")).hostname
                            or "",
                            False,
                        )
                        _, last_status, _ = await navigate_target(
                            page, active_req, headed=headed, force_carsi=True
                        )
                        pdf_res = await _fetch_pdf_in_session(
                            context,
                            page,
                            active_req,
                            dest,
                            headed=headed,
                            captured=captured,
                            last_status=last_status,
                        )
                    if pdf_res is not None:
                        downloaded.append(
                            {
                                "id": t.get("id") or "pdf-main",
                                "kind": "pdf",
                                "name": dest.name,
                                "label": t.get("label") or "Article PDF",
                                "url": pdf_res.get("url"),
                                "local_path": pdf_res["pdf_path"],
                                "mime_type": "application/pdf",
                                "size_bytes": pdf_res["size_bytes"],
                                "page_count": pdf_res["page_count"],
                                "source": pdf_res["source"],
                            }
                        )
                    else:
                        failed.append(
                            {
                                "id": t.get("id") or "pdf-main",
                                "name": dest.name,
                                "url": t.get("url") or page.url,
                                "http_status": last_status,
                                "reason": "pdf_unavailable",
                            }
                        )
                    continue

                item_url = str(t.get("url") or "")
                if not item_url:
                    failed.append({"id": t.get("id"), "name": t.get("name"), "reason": "missing_url"})
                    continue
                try:
                    r = await context.request.get(
                        item_url,
                        headers={"Referer": active_referer} if active_referer else {},
                        timeout=timeout_ms,
                    )
                    last_status = r.status
                    ctype = (r.headers.get("content-type") or "").lower()
                    body = await r.body()
                    if r.status == 200 and len(body) > 256 and "text/html" not in ctype:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(body)
                        downloaded.append(
                            {
                                "id": t.get("id"),
                                "kind": kind,
                                "name": dest.name,
                                "label": t.get("label") or "",
                                "url": item_url,
                                "local_path": str(dest.resolve()),
                                "mime_type": ctype or None,
                                "size_bytes": len(body),
                                "source": t.get("source") or "",
                            }
                        )
                    else:
                        failed.append(
                            {
                                "id": t.get("id"),
                                "name": t.get("name"),
                                "url": item_url,
                                "http_status": r.status,
                                "reason": f"http_{r.status}",
                            }
                        )
                except Exception as exc:
                    failed.append(
                        {
                            "id": t.get("id"),
                            "name": t.get("name"),
                            "url": item_url,
                            "http_status": last_status,
                            "reason": str(exc),
                        }
                    )

            if not downloaded and failed:
                first_f = failed[0]
                raise WorkerError(
                    "service",
                    f"目标资产导出未成功（首个失败项 {first_f.get('id')}: {first_f.get('reason')}）。",
                    stage="download_assets",
                    url=str(
                        first_f.get("url")
                        or page.url
                        or active_req.get("target_url")
                        or ""
                    ),
                    http_status=first_f.get("http_status") or last_status,
                )

            return {
                "ok": True,
                "downloaded": downloaded,
                "failed": failed,
            }

    return await _run_with_channel_fallback(req, _attempt)


async def handle_open_browser(req: dict[str, Any]) -> dict[str, Any]:
    target_url = str(req["target_url"])
    carsi_bound_path = str(req.get("carsi_bound_path") or "")
    publisher_domain = str(req.get("publisher_domain") or "")
    channel = str(req.get("scu_channel") or "carsi")
    timeout_ms = int(float(req.get("timeout_sec") or 35.0) * 1000)

    async with managed_browser(req, headed=True) as (context, page):
        await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        while context.pages:
            await asyncio.sleep(0.5)

    if channel == "carsi" and publisher_domain:
        _set_carsi_bound(carsi_bound_path, publisher_domain, True)
    return {
        "ok": True,
        "opened_url": target_url,
        "channel": channel,
    }


async def dispatch(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "")
    if action == "ocr":
        return handle_ocr(req)
    if action == "check_browser":
        return handle_check_browser(req)
    if action == "fetch_text":
        return await handle_fetch_text(req)
    if action == "probe_assets":
        return await handle_probe_assets(req)
    if action == "download_assets":
        return await handle_download_assets(req)
    if action == "open_browser":
        return await handle_open_browser(req)
    return {"ok": False, "error_kind": "input", "message": f"Unknown worker action: {action}"}


def main() -> None:
    # Keep real stdout fd exclusively for the final single-line IPC JSON response;
    # redirect Python's `sys.stdout` to `sys.stderr` so library prints never corrupt IPC!
    ipc_out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    raw_in = sys.stdin.read()
    try:
        req = json.loads(raw_in) if raw_in.strip() else {}
        res = asyncio.run(dispatch(req))
    except WorkerError as werr:
        res = werr.to_dict()
    except Exception as exc:
        res = {
            "ok": False,
            "error_kind": "service",
            "stage": "worker_exception",
            "message": f"{type(exc).__name__}: {exc}",
            "browser": ENGINE_BROWSER_ID,
        }

    ipc_out.write(json.dumps(res, ensure_ascii=False) + "\n")
    ipc_out.flush()
    ipc_out.close()


if __name__ == "__main__":
    main()
