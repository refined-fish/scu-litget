"""Targeted SCU CARSI (Shibboleth SP WAYFless) institutional binding for major publishers."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import quote, urlparse

from .config import SCU_CARSI_ENTITY_ID, SCU_ID_HOST, SCU_SHIB_IDP_HOST, AppConfig

_CARSI_BOUND_TTL_SEC = 12 * 3600

# Publishers running Atypon Literatum (standard `/action/ssostart?idp=...&redirectUri=...`).
_ATYPON_SSOSTART_HOSTS = frozenset(
    {
        "www.science.org",
        "science.org",
        "www.pnas.org",
        "pnas.org",
        "www.nejm.org",
        "nejm.org",
        "www.thelancet.com",
        "thelancet.com",
        "www.cell.com",
        "cell.com",
        "onlinelibrary.wiley.com",
        "pubs.acs.org",
        "www.tandfonline.com",
        "journals.sagepub.com",
        "dl.acm.org",
        "www.ahajournals.org",
        "pubs.rsna.org",
        "www.atsjournals.org",
        "journals.asm.org",
        "www.annualreviews.org",
    }
)

_ATYPON_SSOSTART_SUFFIXES = (
    ".science.org",
    ".onlinelibrary.wiley.com",
)

# Publishers running standard Shibboleth SP (`/Shibboleth.sso/Login?entityID=...&target=...`).
_SHIBBOLETH_SP_HOSTS = frozenset(
    {
        "academic.oup.com",
        "www.cambridge.org",
        "iopscience.iop.org",
    }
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


def _relative_target_uri(parsed_url: Any) -> str:
    path = parsed_url.path or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    if parsed_url.query:
        return f"{path}?{parsed_url.query}"
    return path


def build_carsi_wayfless_url(
    raw_url: str | None,
    *,
    entity_id: str = SCU_CARSI_ENTITY_ID,
) -> str | None:
    """Build a direct Shibboleth/CARSI WAYFless login URL for supported major publishers.

    Returns `None` for unsupported/unknown domains so callers fall back cleanly.
    """
    if not raw_url:
        return None
    parsed = urlparse(raw_url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None

    host = parsed.hostname.lower()
    https_url = raw_url.strip()
    if parsed.scheme.lower() == "http":
        https_url = f"https://{host}{_relative_target_uri(parsed)}"

    q_idp = quote(entity_id, safe="")
    q_full = quote(https_url, safe="")
    q_rel = quote(_relative_target_uri(parsed), safe="")

    if host in _ATYPON_SSOSTART_HOSTS or any(host.endswith(sfx) for sfx in _ATYPON_SSOSTART_SUFFIXES):
        return f"https://{host}/action/ssostart?idp={q_idp}&redirectUri={q_rel}"

    if host in ("www.nature.com", "nature.com", "link.springer.com"):
        return f"https://sp.springer.com/saml/login?idp={q_idp}&targetUrl={q_full}"

    if host == "ieeexplore.ieee.org":
        return f"https://ieeexplore.ieee.org/servlet/wayf.jsp?entityId={q_idp}&url={q_full}"

    if host == "www.sciencedirect.com":
        return f"https://auth.elsevier.com/ShibAuth/institutionLogin?entityID={q_idp}&appReturnURL={q_full}"

    if host in _SHIBBOLETH_SP_HOSTS:
        return f"https://{host}/Shibboleth.sso/Login?entityID={q_idp}&target={q_full}"

    return None


def _load_bound_map(config: AppConfig) -> dict[str, float]:
    path = config.carsi_state_path
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k).lower(): float(v) for k, v in data.items() if isinstance(v, (int, float))}
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {}


def _save_bound_map(config: AppConfig, mapping: dict[str, float]) -> None:
    config.ensure_data_dir()
    try:
        config.carsi_state_path.write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def is_carsi_domain_bound(config: AppConfig, domain: str | None) -> bool:
    if not domain or not config.storage_state_path.is_file():
        return False
    norm = domain.strip().lower()
    ts = _load_bound_map(config).get(norm)
    if ts is None:
        return False
    return 0 <= (time.time() - ts) < _CARSI_BOUND_TTL_SEC


def mark_carsi_domain_bound(config: AppConfig, domain: str | None) -> None:
    if not domain:
        return
    mapping = _load_bound_map(config)
    mapping[domain.strip().lower()] = time.time()
    _save_bound_map(config, mapping)


def clear_carsi_domain_bound(config: AppConfig, domain: str | None) -> None:
    if not domain:
        return
    mapping = _load_bound_map(config)
    norm = domain.strip().lower()
    if norm in mapping:
        mapping.pop(norm, None)
        _save_bound_map(config, mapping)


def _in_sso_transit(url: str) -> bool:
    low = (url or "").lower()
    return any(marker in low for marker in _SSO_TRANSIT_MARKERS)


async def _try_accept_shibboleth_consent(page: Any) -> bool:
    """Click the SCU Shibboleth IdP attribute-release consent button if presented."""
    host = (urlparse(page.url or "").hostname or "").lower()
    if host != SCU_SHIB_IDP_HOST:
        return False
    try:
        # Never auto-submit if an actual username input is on screen; only handle SAML attribute consent.
        if await page.locator("input[name='j_username']").count() > 0:
            return False
        btn = page.locator(
            "button[name='_eventId_proceed'], input[type='submit'][name='_eventId_proceed']"
        ).first
        if await btn.count() > 0 and await btn.is_visible():
            await btn.click()
            return True
    except Exception:
        pass
    return False


async def bind_carsi_session(
    page: Any,
    wayfless_url: str,
    target_url: str,
    config: AppConfig,
    *,
    headed: bool = False,
) -> int | None:
    """Execute SP-initiated CARSI SSO via WAYFless URL and land on `target_url`."""
    from .institutional import ensure_no_gate_browser

    timeout_ms = int(config.browser_timeout * 1000)
    nav_resp = await page.goto(wayfless_url, wait_until="domcontentloaded", timeout=timeout_ms)
    last_status = getattr(nav_resp, "status", None) if nav_resp is not None else None

    # Allow SAML Redirect/POST hops (`sp -> idp.scu.edu.cn -> id.scu.edu.cn -> idp -> sp`) to settle.
    stalled_on_id = 0
    for _ in range(12):
        await page.wait_for_timeout(1200)
        cur_url = page.url or ""
        cur_host = (urlparse(cur_url).hostname or "").lower()

        if cur_host == SCU_SHIB_IDP_HOST:
            await _try_accept_shibboleth_consent(page)
            continue

        if cur_host == SCU_ID_HOST:
            stalled_on_id += 1
            if stalled_on_id >= 2:
                # Stalled on id.scu.edu.cn (expired root token or 827 mismatch) -> surface ScuAuthRequiredError
                await ensure_no_gate_browser(page, headed=headed, config=config, http_status=last_status)
                break
            continue

        if not _in_sso_transit(cur_url):
            break

        # If publisher SSO entry itself threw a Cloudflare challenge, let ensure_no_gate_browser wait/handle it.
        await ensure_no_gate_browser(page, headed=headed, config=config, http_status=last_status)

    await ensure_no_gate_browser(page, headed=headed, config=config, http_status=last_status)

    target_parsed = urlparse(target_url)
    cur_parsed = urlparse(page.url or "")
    if target_parsed.hostname and (
        (cur_parsed.hostname or "").lower() != target_parsed.hostname.lower()
        or (target_parsed.path and target_parsed.path not in ("", "/") and cur_parsed.path in ("", "/"))
    ):
        final_resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        last_status = getattr(final_resp, "status", None) if final_resp is not None else last_status
        await page.wait_for_timeout(1200)
        await ensure_no_gate_browser(page, headed=headed, config=config, http_status=last_status)

    if target_parsed.hostname and not _in_sso_transit(page.url or ""):
        mark_carsi_domain_bound(config, target_parsed.hostname)

    return last_status
