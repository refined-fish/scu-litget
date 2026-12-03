"""Global AI Agent skill installation and environment diagnostics for scu_lit."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
from typing import Any

from . import __version__
from .browser_auth import BrowserUnavailableError, auth_status, detect_browser_channel
from .config import AppConfig

SKILL_NAME = "literature-retrieval"


def locate_bundled_skill_dir() -> Path:
    """Locate the bundled `literature-retrieval` skill directory from wheel or source checkout."""
    pkg_dir = Path(__file__).resolve().parent
    candidates = [
        pkg_dir / "_skills" / SKILL_NAME,
        pkg_dir.parents[1] / "skill" / SKILL_NAME,
    ]
    for cand in candidates:
        if (cand / "SKILL.md").is_file():
            return cand
    raise FileNotFoundError(
        f"Bundled skill '{SKILL_NAME}' not found. Checked: {', '.join(str(c) for c in candidates)}"
    )


def default_global_skill_targets(
    home: Path | None = None,
    *,
    include_claude: bool = False,
    include_codex: bool = False,
    custom_skill_dir: str | Path | None = None,
) -> list[Path]:
    """Return user-level global skill directories so the skill works across all projects."""
    if custom_skill_dir is not None and str(custom_skill_dir).strip():
        custom_path = Path(custom_skill_dir).expanduser()
        if custom_path.name == SKILL_NAME:
            return [custom_path]
        return [custom_path / SKILL_NAME]

    base_home = Path(home).expanduser() if home is not None else Path.home()
    targets = [
        base_home / ".agents" / "skills" / SKILL_NAME,
        base_home / ".gemini" / "config" / "skills" / SKILL_NAME,
    ]
    if include_claude:
        targets.append(base_home / ".claude" / "skills" / SKILL_NAME)
    if include_codex:
        targets.append(base_home / ".codex" / "skills" / SKILL_NAME)
    return targets


def _is_junction(path: Path) -> bool:
    return hasattr(path, "is_junction") and path.is_junction()


def _path_exists_any(path: Path) -> bool:
    return path.exists() or path.is_symlink() or _is_junction(path)


def _safe_remove_target(dest: Path) -> None:
    """Safely remove an existing skill directory, symlink, or Windows junction without deleting source files."""
    if _is_junction(dest):
        os.rmdir(dest)
        return
    if dest.is_symlink():
        try:
            dest.unlink()
        except OSError:
            os.rmdir(dest)
        return
    if dest.is_dir():
        shutil.rmtree(dest)
        return
    if dest.exists():
        dest.unlink()


def install_global_skill(
    home: Path | None = None,
    *,
    include_claude: bool = False,
    include_codex: bool = False,
    custom_skill_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Install the bundled `literature-retrieval` skill into user-level global directories."""
    src_dir = locate_bundled_skill_dir()
    targets = default_global_skill_targets(
        home=home,
        include_claude=include_claude,
        include_codex=include_codex,
        custom_skill_dir=custom_skill_dir,
    )

    installed: list[dict[str, str]] = []
    for dest in targets:
        dest.parent.mkdir(parents=True, exist_ok=True)
        is_link = dest.is_symlink() or _is_junction(dest)
        if not is_link and dest.exists():
            try:
                if dest.resolve() == src_dir.resolve():
                    installed.append({"path": str(dest), "status": "already_in_place"})
                    continue
            except OSError:
                pass

        if _path_exists_any(dest):
            _safe_remove_target(dest)

        shutil.copytree(src_dir, dest)
        installed.append({"path": str(dest), "status": "installed"})

    return {
        "skill": SKILL_NAME,
        "source_dir": str(src_dir),
        "targets": installed,
    }


def uninstall_global_skill(
    home: Path | None = None,
    *,
    custom_skill_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Remove installed `literature-retrieval` skill copies from user-level global directories."""
    try:
        src_dir = locate_bundled_skill_dir().resolve()
    except FileNotFoundError:
        src_dir = None

    targets = default_global_skill_targets(
        home=home,
        include_claude=True,
        include_codex=True,
        custom_skill_dir=custom_skill_dir,
    )
    removed: list[str] = []
    for dest in targets:
        if not _path_exists_any(dest):
            continue
        is_link = dest.is_symlink() or _is_junction(dest)
        if not is_link and src_dir is not None:
            try:
                if dest.resolve() == src_dir:
                    continue
            except OSError:
                pass
        _safe_remove_target(dest)
        removed.append(str(dest))

    return {"skill": SKILL_NAME, "removed": removed}


async def run_doctor(config: AppConfig, *, home: Path | None = None) -> dict[str, Any]:
    """Inspect CLI installation, local browsers, companion tools, global skills, and SCU auth status."""
    try:
        channel = detect_browser_channel()
        browser_info: dict[str, Any] = {"available": True, "channel": channel}
    except BrowserUnavailableError as exc:
        browser_info = {"available": False, "error": str(exc)}

    try:
        bundled_skill = str(locate_bundled_skill_dir())
    except FileNotFoundError as exc:
        bundled_skill = f"missing: {exc}"

    skill_targets = default_global_skill_targets(
        home=home,
        include_claude=True,
        include_codex=True,
    )
    skill_status = [
        {
            "path": str(t),
            "installed": (t / "SKILL.md").is_file(),
            "is_junction": _is_junction(t),
        }
        for t in skill_targets
    ]

    auth_info = await auth_status(config, try_silent_renew=False)

    return {
        "version": __version__,
        "python": sys.executable,
        "litget_bin": shutil.which("litget"),
        "browser": browser_info,
        "companion_tools": {
            "uv": shutil.which("uv") is not None,
            "paper_search": shutil.which("paper-search") is not None,
            "npx": shutil.which("npx") is not None,
        },
        "bundled_skill_dir": bundled_skill,
        "global_skills": skill_status,
        "auto_login": config.auto_login,
        "data_dir": str(config.data_dir),
        "auth": auth_info,
    }
