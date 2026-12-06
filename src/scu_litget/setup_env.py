"""Global AI Agent skill installation, self-lifecycle management, and diagnostics for scu_litget."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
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
from .models import make_error, make_ok
from .onboarding import onboarding_status

SKILL_NAME = "scu-litget"
LEGACY_SKILL_NAME = "literature-retrieval"
INSTALL_MARKER = ".scu-litget-install.json"
LEGACY_INSTALL_MARKER = ".scu-lit-install.json"
DEFAULT_INSTALL_SPEC = "git+https://github.com/refined-fish/scu-litget.git"
_LEGACY_GIT_SPECS = frozenset(
    {
        "git+https://github.com/refined-fish/scu-lit.git",
        "git+https://github.com/refined-fish/scu-lit",
    }
)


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
    """Locate the bundled `scu-litget` skill directory from wheel or source checkout."""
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
    """Install the bundled `scu-litget` skill into the single `.agents` target."""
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
    """Remove installed `scu-litget` (and legacy managed) skill copies from user-level global directories."""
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
    print("[scu-litget] 正在检查/下载 CloakBrowser 0.6.5 内核（首次约 500 MB）...", file=sys.stderr)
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
        "companion_tools": {"uv": find_uv_binary() is not None},
        "bundled_skill_dir": bundled_skill,
        "global_skills": skill_status,
        "auto_login": config.auto_login,
        "captcha_ocr_available": ocr_available(),
        "captcha_ocr_enabled": config.captcha_ocr,
        "onboarding": onboarding_status(config),
        "data_dir": str(config.data_dir),
        "auth": auth_info,
    }


def find_uv_binary() -> str | None:
    """Locate the `uv` executable on PATH or standard user-level install directories."""
    found = shutil.which("uv")
    if found:
        return found
    exe_name = "uv.exe" if os.name == "nt" else "uv"
    candidates = [
        Path.home() / ".local" / "bin" / exe_name,
        Path.home() / ".cargo" / "bin" / exe_name,
    ]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "uv" / exe_name)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def uv_tool_dirs(uv_bin: str) -> tuple[Path | None, Path | None]:
    """Query `uv` for the active tool venv directory and tool bin directory."""
    tool_dir: Path | None = None
    bin_dir: Path | None = None
    env_tool = os.environ.get("UV_TOOL_DIR", "").strip()
    env_bin = os.environ.get("UV_TOOL_BIN_DIR", "").strip()
    if env_tool:
        tool_dir = Path(env_tool).expanduser()
    if env_bin:
        bin_dir = Path(env_bin).expanduser()

    if tool_dir is None:
        try:
            proc = subprocess.run(
                [uv_bin, "tool", "dir"],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                tool_dir = Path(proc.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    if bin_dir is None:
        try:
            proc = subprocess.run(
                [uv_bin, "tool", "dir", "--bin"],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                bin_dir = Path(proc.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    return tool_dir, bin_dir


def _read_uv_receipt(tool_dir: Path | None) -> dict[str, Any]:
    if tool_dir is None:
        return {}
    receipt_path = tool_dir / "scu-litget" / "uv-receipt.toml"
    if not receipt_path.is_file():
        return {}
    try:
        data = tomllib.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    reqs = data.get("tool", {}).get("requirements", [])
    if not isinstance(reqs, list):
        return {}
    for req in reqs:
        if isinstance(req, dict) and req.get("name") == "scu-litget":
            return req
    return reqs[0] if reqs and isinstance(reqs[0], dict) else {}


def resolve_update_target(
    tool_dir: Path | None,
    *,
    source: str | None = None,
    local_path: str | None = None,
    remote: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Determine `uv tool install` target arguments while preserving editable dev installs unless overridden."""
    chosen = sum([bool(source and source.strip()), local_path is not None, bool(remote)])
    if chosen > 1:
        raise ValueError("`--source`、`--local` 与 `--remote` 不能同时指定。")

    if source and source.strip():
        spec = source.strip()
        return [spec], {"source": spec, "editable": False, "origin": "explicit_source"}

    if local_path is not None:
        target_dir = Path(local_path).expanduser().resolve() if local_path.strip() else Path.cwd().resolve()
        if not (target_dir / "pyproject.toml").is_file():
            raise ValueError(f"`--local` 指定的目录未找到 pyproject.toml：{target_dir}")
        return ["--editable", str(target_dir)], {
            "source": str(target_dir),
            "editable": True,
            "origin": "explicit_local",
        }

    if remote:
        return [DEFAULT_INSTALL_SPEC], {
            "source": DEFAULT_INSTALL_SPEC,
            "editable": False,
            "origin": "explicit_remote",
        }

    receipt = _read_uv_receipt(tool_dir)
    editable_raw = receipt.get("editable")
    if isinstance(editable_raw, str) and editable_raw.strip():
        ed_path = Path(editable_raw)
        if (ed_path / "pyproject.toml").is_file():
            return ["--editable", str(ed_path)], {
                "source": str(ed_path),
                "editable": True,
                "origin": "receipt_editable",
            }

    git_raw = receipt.get("git")
    if isinstance(git_raw, str) and git_raw.strip():
        git_spec = git_raw.strip()
        if not git_spec.startswith("git+"):
            git_spec = f"git+{git_spec}"
        if git_spec.rstrip("/") in _LEGACY_GIT_SPECS:
            git_spec = DEFAULT_INSTALL_SPEC
        return [git_spec], {
            "source": git_spec,
            "editable": False,
            "origin": "receipt_git",
        }

    return [DEFAULT_INSTALL_SPEC], {
        "source": DEFAULT_INSTALL_SPEC,
        "editable": False,
        "origin": "default_remote",
    }


def _evacuate_windows_tool_locks(
    tool_dir: Path | None,
    bin_dir: Path | None,
) -> tuple[list[tuple[Path, Path]], list[Path]]:
    """Move potentially open Windows `.exe`/`.pyd`/`.dll` files aside so `uv` can replace/delete synchronously."""
    if os.name != "nt":
        return [], []

    candidates: list[Path] = []
    if bin_dir is not None:
        candidates.append(bin_dir / "scu-litget.exe")
        candidates.append(bin_dir / "scu-lit.exe")

    if tool_dir is not None:
        for pkg_name in ("scu-litget", "scu-lit"):
            env_root = tool_dir / pkg_name
            if env_root.is_dir():
                for pattern in ("*.exe", "*.pyd", "*.dll"):
                    candidates.extend(env_root.rglob(pattern))

    temp_root = Path(tempfile.gettempdir())
    pid = os.getpid()
    moved_pairs: list[tuple[Path, Path]] = []
    stage_dirs_set: dict[str, Path] = {}
    seen: set[Path] = set()

    for idx, cand in enumerate(candidates):
        if not cand.is_file():
            continue
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        if resolved in seen:
            continue
        seen.add(resolved)

        if cand.drive and temp_root.drive and cand.drive.lower() == temp_root.drive.lower():
            stage_dir = temp_root / f"scu-litget-stage-{pid}"
        else:
            base_parent = tool_dir if (tool_dir is not None and cand.drive.lower() == tool_dir.drive.lower()) else cand.parent
            stage_dir = base_parent / f".scu-litget-stage-{pid}"

        try:
            stage_dir.mkdir(parents=True, exist_ok=True)
            staged = stage_dir / f"{idx}_{cand.name}"
            cand.rename(staged)
            moved_pairs.append((cand, staged))
            stage_dirs_set[str(stage_dir)] = stage_dir
        except OSError:
            continue

    return moved_pairs, list(stage_dirs_set.values())


def _rollback_windows_tool_locks(moved_pairs: list[tuple[Path, Path]]) -> None:
    """Restore evacuated binaries if `uv tool install` failed before replacing them."""
    for orig, staged in reversed(moved_pairs):
        if staged.is_file() and not orig.exists():
            try:
                orig.parent.mkdir(parents=True, exist_ok=True)
                staged.rename(orig)
            except OSError:
                pass


def _cleanup_windows_stage_dirs(stage_dirs: list[Path]) -> None:
    """Delete unlocked staged files immediately and schedule post-exit deletion for active handles."""
    if os.name != "nt":
        return
    remaining: list[Path] = []
    for stage_dir in stage_dirs:
        if not stage_dir.exists():
            continue
        try:
            for item in list(stage_dir.iterdir()):
                try:
                    item.unlink()
                except OSError:
                    pass
            stage_dir.rmdir()
        except OSError:
            pass
        if stage_dir.exists():
            remaining.append(stage_dir)

    if not remaining:
        return

    rm_cmds = " & ".join(f'rmdir /s /q "{d}" >nul 2>nul' for d in remaining)
    cmdline = f"ping -n 3 127.0.0.1 >nul & {rm_cmds}"
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        subprocess.Popen(
            ["cmd.exe", "/d", "/c", cmdline],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        pass


def _locate_installed_cli(bin_dir: Path | None) -> Path | None:
    exe_name = "scu-litget.exe" if os.name == "nt" else "scu-litget"
    candidates: list[Path] = []
    if bin_dir is not None:
        candidates.append(bin_dir / exe_name)
    which_hit = shutil.which("scu-litget")
    if which_hit:
        candidates.append(Path(which_hit))
    candidates.append(Path.home() / ".local" / "bin" / exe_name)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def self_update_cli(
    *,
    source: str | None = None,
    local_path: str | None = None,
    remote: bool = False,
    browser: str = "install",
    no_init: bool = False,
    login: bool = False,
) -> tuple[dict[str, Any], int]:
    """Rebuild the isolated `uv tool` environment cleanly and synchronize Skill + CloakBrowser kernel."""
    previous_version = __version__
    uv_bin = find_uv_binary()
    if not uv_bin:
        return (
            make_error(
                "uv_unavailable",
                "未检测到 `uv`，无法执行内置更新。",
                hint="请确认 `uv` 已安装并位于 PATH（例如 `~/.local/bin`）。",
            ),
            4,
        )

    tool_dir, bin_dir = uv_tool_dirs(uv_bin)
    target_args, target_meta = resolve_update_target(
        tool_dir,
        source=source,
        local_path=local_path,
        remote=remote,
    )

    moved_pairs, stage_dirs = _evacuate_windows_tool_locks(tool_dir, bin_dir)
    try:
        subprocess.run(
            [uv_bin, "tool", "uninstall", "scu-lit"],
            check=False,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        pass

    install_cmd = [uv_bin, "tool", "install", "--python", "3.12", "--force", "--reinstall", *target_args]
    print("[scu-litget] 正在通过 uv 重建隔离运行环境并清理废弃旧依赖...", file=sys.stderr)
    try:
        proc = subprocess.run(
            install_cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _rollback_windows_tool_locks(moved_pairs)
        _cleanup_windows_stage_dirs(stage_dirs)
        return (
            make_error(
                "update_failed",
                f"调用 uv 更新失败：{type(exc).__name__}: {exc}",
                details=target_meta,
            ),
            5,
        )

    if proc.returncode != 0:
        _rollback_windows_tool_locks(moved_pairs)
        _cleanup_windows_stage_dirs(stage_dirs)
        return (
            make_error(
                "update_failed",
                "通过 uv 重建并更新隔离运行环境失败。",
                details={
                    **target_meta,
                    "exit_code": proc.returncode,
                    "stderr_tail": (proc.stderr or "")[-2000:],
                    "stdout_tail": (proc.stdout or "")[-2000:],
                },
            ),
            5,
        )

    try:
        subprocess.run([uv_bin, "tool", "update-shell"], check=False, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass

    new_cli = _locate_installed_cli(bin_dir)
    if new_cli is None:
        _cleanup_windows_stage_dirs(stage_dirs)
        return (
            make_error(
                "update_setup_failed",
                "uv 环境更新成功，但未能定位新安装的 `scu-litget` 可执行文件。",
                hint="请重新打开终端后运行 `scu-litget setup`。",
                details=target_meta,
            ),
            5,
        )

    setup_cmd = [str(new_cli), "setup", "--browser", browser, "--compact"]
    if no_init:
        setup_cmd.append("--no-init")
    if login:
        setup_cmd.append("--login")

    print("[scu-litget] 正在同步全局受管 Skill、校验 CloakBrowser 0.6.5 内核与配置...", file=sys.stderr)
    try:
        setup_proc = subprocess.run(
            setup_cmd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _cleanup_windows_stage_dirs(stage_dirs)
        return (
            make_error(
                "update_setup_failed",
                f"更新后执行初始化同步失败：{type(exc).__name__}: {exc}",
                details=target_meta,
            ),
            5,
        )

    _cleanup_windows_stage_dirs(stage_dirs)

    setup_payload: dict[str, Any] = {}
    raw_out = (setup_proc.stdout or "").strip()
    if raw_out:
        last_line = raw_out.splitlines()[-1].strip()
        try:
            parsed = json.loads(last_line)
            if isinstance(parsed, dict):
                setup_payload = parsed
        except json.JSONDecodeError:
            setup_payload = {"raw_stdout": raw_out[-2000:]}

    setup_data = setup_payload.get("data") if isinstance(setup_payload.get("data"), dict) else {}
    doctor_data = setup_data.get("doctor") if isinstance(setup_data.get("doctor"), dict) else {}
    current_version = str(doctor_data.get("version") or previous_version)

    if setup_proc.returncode != 0 or setup_payload.get("ok") is False:
        return (
            make_error(
                "update_setup_failed",
                "主程序已更新，但后续组件或 Skill 同步未完全成功。",
                details={
                    "previous_version": previous_version,
                    "current_version": current_version,
                    **target_meta,
                    "setup_exit_code": setup_proc.returncode,
                    "setup": setup_payload,
                },
            ),
            setup_proc.returncode or 5,
        )

    return (
        make_ok(
            {
                "previous_version": previous_version,
                "current_version": current_version,
                **target_meta,
                "uv_reinstalled": True,
                "setup": setup_data or setup_payload,
            }
        ),
        0,
    )


def uninstall_uv_tool_env() -> dict[str, Any]:
    """Remove the `scu-litget` (and legacy `scu-lit`) isolated `uv tool` environment without touching `uv` itself."""
    uv_bin = find_uv_binary()
    if not uv_bin:
        return {"status": "uv_not_found", "removed_packages": []}

    tool_dir, bin_dir = uv_tool_dirs(uv_bin)
    exe_suffix = ".exe" if os.name == "nt" else ""
    had_legacy = bool(
        (tool_dir and (tool_dir / "scu-lit").exists())
        or (bin_dir and (bin_dir / f"scu-lit{exe_suffix}").exists())
    )
    had_current = bool(
        (tool_dir and (tool_dir / "scu-litget").exists())
        or (bin_dir and (bin_dir / f"scu-litget{exe_suffix}").exists())
    )

    _, stage_dirs = _evacuate_windows_tool_locks(tool_dir, bin_dir)
    removed_packages: list[str] = []

    try:
        leg_proc = subprocess.run(
            [uv_bin, "tool", "uninstall", "scu-lit"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if leg_proc.returncode == 0 or had_legacy:
            if leg_proc.returncode == 0:
                removed_packages.append("scu-lit")
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        proc = subprocess.run(
            [uv_bin, "tool", "uninstall", "scu-litget"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _cleanup_windows_stage_dirs(stage_dirs)
        return {
            "status": "failed",
            "removed_packages": removed_packages,
            "error": f"{type(exc).__name__}: {exc}",
        }

    _cleanup_windows_stage_dirs(stage_dirs)

    combined_msg = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    if proc.returncode == 0:
        removed_packages.append("scu-litget")
        return {"status": "uninstalled", "removed_packages": removed_packages}

    if ("nothing to uninstall" in combined_msg or "not installed" in combined_msg) and not had_current:
        return {
            "status": "uninstalled" if removed_packages else "not_installed",
            "removed_packages": removed_packages,
        }

    return {
        "status": "failed",
        "removed_packages": removed_packages,
        "exit_code": proc.returncode,
        "stderr_tail": (proc.stderr or "")[-1000:],
    }
