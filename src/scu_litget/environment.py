"""Runtime environment detection and platform/system-library hints.

The target architecture uses CloakBrowser 0.6.5 for all browser work; there is no system Chrome /
Edge / Playwright Chromium selection. This module only answers: is a human terminal/GUI available,
which platform are we on, and which Linux system libraries should `scu-litget doctor` suggest?
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from typing import Any


def is_interactive() -> bool:
    """True when a human can answer prompts (stdin and stderr are both TTYs)."""
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stderr and sys.stderr.isatty())
    except (AttributeError, ValueError):
        return False


def is_remote_session() -> bool:
    return any(os.environ.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))


def has_gui() -> bool:
    """Best-effort check whether a visible browser window can be shown to the current user."""
    override = (os.environ.get("SCU_LITGET_GUI") or os.environ.get("LITGET_GUI") or "").strip().lower()
    if override in ("0", "false", "no", "off"):
        return False
    if override in ("1", "true", "yes", "on"):
        return True
    if sys.platform.startswith("linux") or sys.platform.startswith(("freebsd", "openbsd")):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return not is_remote_session()


def cloakbrowser_available() -> bool:
    return importlib.util.find_spec("cloakbrowser") is not None


def cloakbrowser_install_command() -> str:
    return f'"{sys.executable}" -m cloakbrowser install'


def linux_library_hints() -> list[str]:
    """Return apt package names commonly required by Chromium on minimal Linux images."""
    if not sys.platform.startswith("linux"):
        return []
    return [
        "libnss3",
        "libgbm1",
        "libasound2",
        "libatk-bridge2.0-0",
        "libgtk-3-0",
        "libx11-xcb1",
        "libxcomposite1",
        "libxdamage1",
        "libxrandr2",
        "libpango-1.0-0",
        "libcups2",
        "libdrm2",
        "libxkbcommon0",
        "fonts-noto-cjk",
        "libgl1",
    ]


def install_hints() -> list[str]:
    hints = [
        "运行 `scu-litget setup`（或 `python -m cloakbrowser install`）下载 CloakBrowser 0.6.5 内核；",
        "确认已安装 `cloakbrowser==0.6.5` 与 `playwright==1.62.0`；",
    ]
    packages = linux_library_hints()
    if packages:
        hints.append("Linux 如缺系统库，使用发行版包管理器安装：" + " ".join(packages))
    return hints


def environment_summary() -> dict[str, Any]:
    return {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "gui_available": has_gui(),
        "interactive_terminal": is_interactive(),
        "remote_session": is_remote_session(),
        "cloakbrowser_installed": cloakbrowser_available(),
        "cloakbrowser_install_command": cloakbrowser_install_command(),
        "linux_library_hints": linux_library_hints(),
        "uv": shutil.which("uv"),
    }
