"""Global AI Agent skill installation and environment diagnostics for scu_lit."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .auth import auth_status
from .browser_auth import cloakbrowser_available
from .captcha_ocr import ocr_available
from .config import AppConfig
from .environment import (
    cloakbrowser_install_command,
    environment_summary,
    install_hints,
)
from .onboarding import onboarding_status

SKILL_NAME = "scu-litget"
LEGACY_SKILL_NAME = "literature-retrieval"
INSTALL_MARKER = ".scu-litget-install.json"
LEGACY_INSTALL_MARKER = ".scu-lit-install.json"


def _package_version(name: str) -> str | None:
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:
        return None


def _write_installation_manifest(config: AppConfig, browser_info: dict[str, Any]) -> None:
    """Record what this installer owns, so update/uninstall never deletes unrelated components."""
    config.ensure_data_dir()
    manifest = {
        "app": "scu-litget",
        "version": __version__,
        "installed_at": int(time.time()),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "components": {
            "scu-litget": __version__,
            "playwright": _package_version("playwright"),
            "cloakbrowser": _package_version("cloakbrowser"),
            "ddddocr": _package_version("ddddocr"),
        },
        "cloakbrowser": {
            "cache_dir": browser_info.get("cache_dir"),
            "binary": browser_info.get("binary"),
        },
        "paths": {
            "config_path": str(config.config_path),
            "data_dir": str(config.data_dir),
            "browser_cache_dir": str(config.browser_cache_dir),
            "browser_profile_dir": str(config.browser_profile_dir),
        },
    }
    try:
        config.installation_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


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
    custom_skill_dir: str | Path | None = None,
) -> list[Path]:
    """Return the single user-level Skill directory (`.agents/skills` unless custom)."""
    if custom_skill_dir is not None and str(custom_skill_dir).strip():
        custom_path = Path(custom_skill_dir).expanduser()
        if custom_path.name == SKILL_NAME:
            return [custom_path]
        return [custom_path / SKILL_NAME]

    base_home = Path(home).expanduser() if home is not None else Path.home()
    return [base_home / ".agents" / "skills" / SKILL_NAME]


def _legacy_global_skill_targets(home: Path | None = None) -> list[Path]:
    """Old skill locations that this project may have created under earlier names/policies."""
    base_home = Path(home).expanduser() if home is not None else Path.home()
    out: list[Path] = [base_home / ".agents" / "skills" / LEGACY_SKILL_NAME]
    for name in (SKILL_NAME, LEGACY_SKILL_NAME):
        out.extend(
            [
                base_home / ".gemini" / "config" / "skills" / name,
                base_home / ".claude" / "skills" / name,
                base_home / ".codex" / "skills" / name,
            ]
        )
    return out


def _is_junction(path: Path) -> bool:
    return hasattr(path, "is_junction") and path.is_junction()


def _path_exists_any(path: Path) -> bool:
    return path.exists() or path.is_symlink() or _is_junction(path)


def _is_managed_install(dest: Path) -> bool:
    """Return True only for a directory this project installed (marker or v0.2 signature)."""
    for marker_name in (INSTALL_MARKER, LEGACY_INSTALL_MARKER):
        try:
            marker = dest / marker_name
            if marker.is_file() and isinstance(json.loads(marker.read_text(encoding="utf-8")), dict):
                return True
        except (OSError, json.JSONDecodeError):
            continue
    # Recognize v0.2.0's markerless `literature-retrieval` skill copies (never matches user skills).
    if dest.name == LEGACY_SKILL_NAME:
        try:
            skill_md = dest / "SKILL.md"
            ref_md = dest / "references" / "cli-and-publishers.md"
            if skill_md.is_file() and ref_md.is_file():
                head = skill_md.read_text(encoding="utf-8", errors="ignore")[:2000]
                if "litget" in head and ("Sichuan University" in head or "WebVPN" in head):
                    return True
        except OSError:
            pass
    return False


def ensure_managed_skill_up_to_date(home: Path | None = None) -> bool:
    """Silently refresh the managed `.agents/skills/scu-litget` copy after `uv tool upgrade`."""
    targets = default_global_skill_targets(home=home)
    if not targets:
        return False
    dest = targets[0]
    marker = dest / INSTALL_MARKER
    if not marker.is_file():
        return False
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(meta, dict) or meta.get("version") == __version__:
        return False
    try:
        install_global_skill(home=home)
        return True
    except Exception:
        return False


def _write_install_marker(dest: Path) -> None:
    try:
        (dest / INSTALL_MARKER).write_text(
            json.dumps({"app": "scu-litget", "version": __version__, "installed_at": int(time.time())}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _backup_existing(dest: Path) -> Path | None:
    """Move a pre-existing unmanaged directory aside instead of deleting user data."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = dest.with_name(f"{dest.name}.backup-{stamp}")
    suffix = 1
    while _path_exists_any(backup):
        backup = dest.with_name(f"{dest.name}.backup-{stamp}-{suffix}")
        suffix += 1
    try:
        dest.rename(backup)
        return backup
    except OSError:
        return None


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
    custom_skill_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Install the bundled `literature-retrieval` skill into the single `.agents` target."""
    src_dir = locate_bundled_skill_dir()
    targets = default_global_skill_targets(
        home=home,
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

        backup: Path | None = None
        if _path_exists_any(dest):
            if is_link:
                _safe_remove_target(dest)
            elif _is_managed_install(dest):
                _safe_remove_target(dest)
            else:
                # Do not destroy a hand-written/user-managed skill directory: move it aside.
                backup = _backup_existing(dest)
                if backup is None:
                    installed.append({"path": str(dest), "status": "skipped_unmanaged"})
                    continue

        shutil.copytree(src_dir, dest)
        _write_install_marker(dest)
        entry = {"path": str(dest), "status": "installed"}
        if backup is not None:
            entry["status"] = "installed_with_backup"
            entry["backup"] = str(backup)
        installed.append(entry)

    # Remove old managed per-agent copies so there is no duplicate Skill.
    legacy_removed: list[str] = []
    for legacy in _legacy_global_skill_targets(home):
        if _path_exists_any(legacy) and _is_managed_install(legacy):
            _safe_remove_target(legacy)
            legacy_removed.append(str(legacy))

    return {
        "skill": SKILL_NAME,
        "source_dir": str(src_dir),
        "targets": installed,
        "legacy_removed": legacy_removed,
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
        custom_skill_dir=custom_skill_dir,
    )
    targets += _legacy_global_skill_targets(home)
    removed: list[str] = []
    skipped: list[str] = []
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
        if not is_link and not _is_managed_install(dest):
            # Never delete a skill directory this project did not install.
            skipped.append(str(dest))
            continue
        _safe_remove_target(dest)
        removed.append(str(dest))

    return {"skill": SKILL_NAME, "removed": removed, "skipped": skipped}


def _cloakbrowser_info(config: AppConfig) -> dict[str, Any]:
    info: dict[str, Any] = {
        "available": cloakbrowser_available(),
        "cache_dir": str(config.browser_cache_dir),
        "install_command": cloakbrowser_install_command(),
    }
    if not info["available"]:
        info["install_hints"] = install_hints()
        return info
    os.environ["CLOAKBROWSER_CACHE_DIR"] = str(config.browser_cache_dir)
    try:
        import cloakbrowser

        binary = cloakbrowser.binary_info()
        if isinstance(binary, dict):
            info["binary"] = binary
    except Exception as exc:
        info["binary_error"] = f"{type(exc).__name__}: {exc}"
    return info


def setup_cloakbrowser(config: AppConfig, mode: str = "install") -> dict[str, Any]:
    """Ensure the CloakBrowser 0.6.5 kernel is installed in the project-private cache."""
    config.ensure_data_dir()
    config.browser_cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ["CLOAKBROWSER_CACHE_DIR"] = str(config.browser_cache_dir)
    result: dict[str, Any] = {
        "mode": mode,
        "cache_dir": str(config.browser_cache_dir),
        "install_command": cloakbrowser_install_command(),
    }
    if not cloakbrowser_available():
        result.update({"status": "missing_package", "install_hints": install_hints()})
        return result
    if mode == "skip":
        result.update({"status": "skipped", "info": _cloakbrowser_info(config)})
        _write_installation_manifest(config, result["info"])
        return result
    cmd = [sys.executable, "-m", "cloakbrowser", "install"]
    print("[litget] 正在检查/下载 CloakBrowser 0.6.5 内核（首次约 500 MB）...", file=sys.stderr)
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            timeout=1800,
            env={**os.environ},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        result["exit_code"] = proc.returncode
        if proc.stdout:
            result["stdout_tail"] = proc.stdout[-2000:]
        if proc.stderr:
            result["stderr_tail"] = proc.stderr[-2000:]
    except (OSError, subprocess.SubprocessError) as exc:
        result.update({"status": "install_failed", "error": f"{type(exc).__name__}: {exc}"})
        return result
    result["info"] = _cloakbrowser_info(config)
    result["status"] = "installed" if result["exit_code"] == 0 else "install_failed"
    _write_installation_manifest(config, result["info"])
    return result


async def run_doctor(config: AppConfig, *, home: Path | None = None) -> dict[str, Any]:
    """Inspect CLI installation, environment, CloakBrowser kernel, Skill, config and SCU auth."""
    env_info = environment_summary()
    browser_info = _cloakbrowser_info(config)

    try:
        bundled_skill = str(locate_bundled_skill_dir())
    except FileNotFoundError as exc:
        bundled_skill = f"missing: {exc}"

    skill_targets = default_global_skill_targets(
        home=home,
        custom_skill_dir=None,
    )
    skill_status = [
        {
            "path": str(t),
            "installed": (t / "SKILL.md").is_file(),
            "managed": _is_managed_install(t),
            "is_junction": _is_junction(t),
        }
        for t in skill_targets
    ]

    auth_info = await auth_status(config, try_silent_renew=False)

    return {
        "version": __version__,
        "python": sys.executable,
        "scu_litget_bin": shutil.which("scu-litget"),
        "environment": env_info,
        "browser": browser_info,
        "config": config.public_dict(),
        "companion_tools": {"uv": shutil.which("uv") is not None},
        "bundled_skill_dir": bundled_skill,
        "global_skills": skill_status,
        "auto_login": config.auto_login,
        "captcha_ocr_available": ocr_available(),
        "captcha_ocr_enabled": config.captcha_ocr,
        "onboarding": onboarding_status(config),
        "data_dir": str(config.data_dir),
        "auth": auth_info,
    }
