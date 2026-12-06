"""Detectors for anti-bot challenges and SCU login redirects.

These functions only classify pages. Resolution is handled by the CloakBrowser layer: it waits for
JS challenges and falls back to `--headed` human verification if the gate remains.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from .config import SCU_ID_HOST, WEBVPN_HOST

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)

_CLOUDFLARE_WAF_BLOCK_MARKERS = (
    "::cloudflare_error_",
    "there was a problem providing the content you requested",
    "attention required! | cloudflare",
)

_CLOUDFLARE_MARKERS = (
    "just a moment...",
    "请稍候",
    "/cdn-cgi/challenge-platform/",
    "cf-turnstile",
    "cf_chl_opt",
    "checking your browser before accessing",
)

_CAPTCHA_MARKERS = (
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


def html_title(html_text: str) -> str:
    m = _TITLE_RE.search((html_text or "")[:20000])
    return " ".join(m.group(1).split()) if m else ""


def classify_gate_signals(url: str, title: str, html_text: str) -> dict[str, str] | None:
    """Classify a fetched page as anti-bot challenge, SCU login redirect, or normal (None)."""
    low_url = (url or "").lower()
    low_title = (title or "").lower()
    # Publisher pages (e.g. Elsevier) can inline >800 KB of base64 @font-face CSS in <style> before <body>.
    stripped_html = _STYLE_RE.sub(" ", html_text or "")
    low_html = (stripped_html[:40000] + "\n" + stripped_html[-20000:]).lower() if len(stripped_html) > 60000 else stripped_html.lower()

    # 1. Anti-bot / CAPTCHA / Proof-of-Work challenges (highest priority)
    for marker in _CLOUDFLARE_MARKERS:
        if marker in low_title or marker in low_html or marker in low_url:
            return {
                "kind": "human_verification_required",
                "reason": "cloudflare_challenge",
                "message": "Target site presented a Cloudflare/Turnstile human verification challenge.",
            }
    for marker in _CLOUDFLARE_WAF_BLOCK_MARKERS:
        if marker in low_title or marker in low_html or marker in low_url:
            return {
                "kind": "human_verification_required",
                "reason": "cloudflare_waf_block",
                "message": "Target site blocked automated access via Cloudflare WAF.",
            }
    for marker in _CAPTCHA_MARKERS:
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
        if (
            "/login" in low_url
            or "one_time_login" in low_html
            or '"code":"827"' in low_html
            or "browser mismatch" in low_html
        ):
            return {
                "kind": "scu_auth_required",
                "reason": "scu_idaas_login_redirect",
                "message": "SCU unified identity authentication (id.scu.edu.cn) is required.",
            }
    return None
