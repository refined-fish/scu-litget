"""CloakBrowser-only browser engine used by the SCU institutional fetch path.

Playwright 1.62 is the API/protocol layer; CloakBrowser 0.6.5 provides the stealth Chromium kernel.
The kernel is downloaded into the project data directory (`browser/cloakbrowser`) and never uses
the system Chrome/Edge. There is no standard-Playwright or CDP fallback in the target architecture.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator

from filelock import FileLock, Timeout

from .config import AppConfig
from .errors import BrowserUnavailableError
from .gates import classify_gate_signals
from .session_store import load_storage_state, save_storage_state

# Keep CloakBrowser pinned to 0.6.5 without background binary updates or PyPI upgrade warnings.
os.environ.setdefault("CLOAKBROWSER_AUTO_UPDATE", "false")

if TYPE_CHECKING:  # pragma: no cover
    from playwright.async_api import BrowserContext, Page


def cloakbrowser_available() -> bool:
    try:
        import cloakbrowser  # noqa: F401
    except Exception:
        return False
    return True


async def detect_challenge_gate(page: "Page") -> dict[str, str] | None:
    """Inspect the current page for an anti-bot challenge or SCU login gate."""
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        html_text = await page.content()
    except Exception:
        html_text = ""
    return classify_gate_signals(page.url or "", title, html_text)


async def export_context_storage_state(context: "BrowserContext", config: AppConfig) -> None:
    save_storage_state(config, await context.storage_state())


async def _seed_cookies(context: "BrowserContext", config: AppConfig) -> None:
    """Inject persisted SCU/publisher cookies into the private CloakBrowser profile."""
    state = load_storage_state(config)
    cookies: list[dict[str, Any]] = []
    now = time.time()
    for cookie in (state or {}).get("cookies") or []:
        if not isinstance(cookie, dict) or not cookie.get("name") or not cookie.get("domain"):
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires < now:
            continue
        cookies.append(cookie)
    if not cookies:
        return
    try:
        await context.add_cookies(cookies)
    except Exception:
        # A stale/invalid cookie must never prevent the page fetch.
        pass


@asynccontextmanager
async def open_browser_context(
    config: AppConfig,
    *,
    headed: bool = False,
) -> AsyncIterator[tuple["BrowserContext", "Page"]]:
    """Open a persistent CloakBrowser context under the project-private cache."""
    os.environ["CLOAKBROWSER_CACHE_DIR"] = str(config.browser_cache_dir)
    os.environ.setdefault("CLOAKBROWSER_AUTO_UPDATE", "false")
    try:
        import cloakbrowser  # type: ignore[import-not-found]
    except Exception:
        raise BrowserUnavailableError(
            "未安装 CloakBrowser 0.6.5。请运行安装脚本或 `uv tool install \"scu-lit[cloak]\"`，"
            "并执行 `python -m cloakbrowser install` 下载内核。"
        ) from None

    config.ensure_data_dir()
    config.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    effective_headed = headed or not config.browser_headless
    try:
        info = cloakbrowser.binary_info() if hasattr(cloakbrowser, "binary_info") else None
    except Exception:
        info = None
    if isinstance(info, dict) and not info.get("installed"):
        raise BrowserUnavailableError(
            "CloakBrowser 0.6.5 内核尚未安装到私有缓存；请运行 "
            "`python -m cloakbrowser install`，或重新运行安装脚本。"
        )
    profile_lock = FileLock(
        str(config.browser_profile_dir) + ".lock",
        timeout=min(config.browser_timeout, 30.0),
        thread_local=False,
    )
    acquired = False
    context: "BrowserContext | None" = None
    opened = False
    try:
        try:
            await asyncio.to_thread(profile_lock.acquire)
            acquired = True
        except Timeout:
            raise BrowserUnavailableError(
                "CloakBrowser 配置目录正被另一个 litget 进程使用；请等待其结束后重试。"
            ) from None

        launch_kwargs: dict[str, Any] = {
            "headless": not effective_headed,
            "locale": "zh-CN",
            "timezone": "Asia/Shanghai",
            "color_scheme": "light",
            "viewport": {"width": 1440, "height": 900},
            "humanize": False,
        }
        try:
            with contextlib.redirect_stdout(sys.stderr):
                context = await cloakbrowser.launch_persistent_context_async(
                    user_data_dir=str(config.browser_profile_dir),
                    **launch_kwargs,
                )
            await _seed_cookies(context, config)
            page = context.pages[0] if context.pages else await context.new_page()
            opened = True
            yield context, page
        except BrowserUnavailableError:
            raise
        except Exception as exc:
            if opened:
                raise
            raise BrowserUnavailableError(
                "CloakBrowser 启动失败（检查内核下载、系统库与网络）："
                f"{type(exc).__name__}: {exc}"
            ) from None
        finally:
            if context is not None:
                try:
                    await export_context_storage_state(context, config)
                except Exception:
                    pass
                try:
                    await context.close()
                except Exception:
                    pass
    finally:
        if acquired:
            profile_lock.release()
