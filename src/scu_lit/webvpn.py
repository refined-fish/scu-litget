"""SCU WebVPN v2 URL rewriting, ACL probing, and domain routing."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import httpx

from .config import DEFAULT_UA, WEBVPN_HOST

# Seeded from live verification against webvpn.scu.edu.cn (2026-11-30).
# True: WebVPN subdomain responds with 200/302 (accessible via WebVPN once authenticated).
# False: WebVPN subdomain directly returns 403 (must use CARSI / library link fallback).
KNOWN_WEBVPN_ACL: dict[str, bool] = {
    "www.sciencedirect.com": True,
    "pdf.sciencedirectassets.com": True,
    "www.cell.com": True,
    "link.springer.com": True,
    "www.nature.com": True,
    "onlinelibrary.wiley.com": True,
    "jamanetwork.com": True,
    "academic.oup.com": True,
    "www.tandfonline.com": True,
    "journals.sagepub.com": True,
    "pubs.acs.org": True,
    "pubs.rsc.org": True,
    "ieeexplore.ieee.org": True,
    "kns.cnki.net": True,
    "www.wanfangdata.com.cn": True,
    "lib.scu.edu.cn": True,
    "id.scu.edu.cn": True,
    "www.thelancet.com": False,
    "www.science.org": False,
    "www.pnas.org": False,
    "www.nejm.org": False,
    "www.bmj.com": False,
    "journals.lww.com": False,
    "api.elsevier.com": False,
}

_VPN_SUBDOMAIN_RE = re.compile(r"^(https?)-([a-z0-9-]+)-(\d+)$", re.IGNORECASE)
_ACL_CACHE_TTL_SEC = 7 * 24 * 3600


def escape_webvpn_host(host: str) -> str:
    """Convert raw hostname to SCU WebVPN v2 label (`-` -> `--`, `.` -> `-`)."""
    return host.strip().lower().replace("-", "--").replace(".", "-")


def unescape_webvpn_host(escaped: str) -> str:
    """Restore raw hostname from SCU WebVPN v2 label."""
    placeholder = "\x00"
    return escaped.replace("--", placeholder).replace("-", ".").replace(placeholder, "-").lower()


def is_webvpn_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == WEBVPN_HOST or host.endswith(f".{WEBVPN_HOST}")


def to_webvpn_url(raw_url: str) -> str:
    """Rewrite an http(s) URL into SCU WebVPN v2 subdomain format."""
    if is_webvpn_url(raw_url):
        return raw_url

    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "https").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme for WebVPN: {scheme}")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"Invalid URL missing hostname: {raw_url}")

    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80

    escaped_host = escape_webvpn_host(hostname)
    vpn_netloc = f"{scheme}-{escaped_host}-{port}.{WEBVPN_HOST}"
    return urlunparse(("https", vpn_netloc, parsed.path or "/", parsed.params, parsed.query, parsed.fragment))


def from_webvpn_url(vpn_url: str) -> str:
    """Convert a SCU WebVPN v2 subdomain URL back to its original URL."""
    parsed = urlparse(vpn_url)
    host = (parsed.hostname or "").lower()
    suffix = f".{WEBVPN_HOST}"
    if not host.endswith(suffix):
        return vpn_url

    prefix = host[: -len(suffix)]
    m = _VPN_SUBDOMAIN_RE.match(prefix)
    if not m:
        return vpn_url

    orig_scheme = m.group(1).lower()
    orig_host = unescape_webvpn_host(m.group(2))
    orig_port = int(m.group(3))
    default_port = 443 if orig_scheme == "https" else 80
    netloc = orig_host if orig_port == default_port else f"{orig_host}:{orig_port}"
    return urlunparse((orig_scheme, netloc, parsed.path or "/", parsed.params, parsed.query, parsed.fragment))


def _load_acl_cache(cache_path: Path | None) -> dict[str, dict[str, object]]:
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_acl_cache(cache_path: Path | None, cache: dict[str, dict[str, object]]) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


async def probe_webvpn_acl(
    domain: str,
    *,
    cache_path: Path | None = None,
    timeout: float = 8.0,
    force_refresh: bool = False,
) -> bool:
    """Check whether a domain is permitted by SCU WebVPN (`200`/`3xx` vs `403`).

    Uses `trust_env=False` so `.edu.cn` requests connect directly without system proxy interference.
    """
    norm_domain = domain.strip().lower()
    if not norm_domain:
        return False

    if not force_refresh and norm_domain in KNOWN_WEBVPN_ACL:
        return KNOWN_WEBVPN_ACL[norm_domain]

    cache = _load_acl_cache(cache_path)
    if not force_refresh and norm_domain in cache:
        entry = cache[norm_domain]
        ts = float(entry.get("checked_at", 0) or 0)
        if time.time() - ts < _ACL_CACHE_TTL_SEC and isinstance(entry.get("allowed"), bool):
            return bool(entry["allowed"])

    probe_url = to_webvpn_url(f"https://{norm_domain}/")
    allowed = False
    try:
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
            headers={"User-Agent": DEFAULT_UA},
        ) as client:
            resp = await client.get(probe_url)
            # Unauthenticated WebVPN returns 302 to webvpn.scu.edu.cn/?returnUrl=... for allowed domains,
            # and HTTP 403 for domains outside WebVPN's whitelist.
            allowed = resp.status_code != 403 and resp.status_code < 500
    except httpx.HTTPError:
        allowed = False

    cache[norm_domain] = {"allowed": allowed, "checked_at": int(time.time())}
    _save_acl_cache(cache_path, cache)
    return allowed
