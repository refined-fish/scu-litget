"""Unit tests for on-demand auto-login recovery, global skill installation, and CLI flags."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scu_litget import auth, cli
from scu_litget.auth import run_with_scu_auth_retry
from scu_litget.cli import build_parser
from scu_litget.config import AppConfig
from scu_litget.errors import ScuAuthRequiredError
from scu_litget.setup_env import (
    DEFAULT_INSTALL_SPEC,
    SKILL_NAME,
    install_global_skill,
    locate_bundled_skill_dir,
    resolve_update_target,
    self_update_cli,
    uninstall_global_skill,
    uninstall_uv_tool_env,
)


def _make_test_config(tmp_path: Path, *, auto_login: bool = True) -> AppConfig:
    return AppConfig(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "downloads",
        http_timeout=10.0,
        browser_timeout=15.0,
        login_timeout=30.0,
        auto_login=auto_login,
    )


async def test_run_with_scu_auth_retry_auto_logins_when_missing_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    monkeypatch.setattr(auth, "is_interactive", lambda: True)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "http_sso_renew", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(auth, "auth_login", mock_login)

    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        return "ok-pdf"

    result = await run_with_scu_auth_retry(op, cfg, headed=False, auto_login=True)
    assert result == "ok-pdf"
    assert calls == 1
    mock_login.assert_awaited_once()
    assert mock_login.await_args.kwargs["skip_if_authenticated"] is True


async def test_run_with_scu_auth_retry_noninteractive_requires_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    monkeypatch.setattr(auth, "is_interactive", lambda: False)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    sso = AsyncMock(return_value=False)
    monkeypatch.setattr(auth, "http_sso_renew", sso)
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(auth, "auth_login", mock_login)

    async def op() -> str:
        return "should-not-run"

    with pytest.raises(ScuAuthRequiredError) as exc:
        await run_with_scu_auth_retry(op, cfg, headed=False, auto_login=True)
    assert exc.value.reason == "login_required"
    mock_login.assert_not_awaited()
    sso.assert_not_awaited()


async def test_run_with_scu_auth_retry_noninteractive_auto_logins_when_credentials_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    cfg.save_credentials("2024001", "secret-pw")
    monkeypatch.setattr(auth, "is_interactive", lambda: False)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True, "method": "saved_credentials"})
    monkeypatch.setattr(auth, "auth_login", mock_login)

    async def op() -> str:
        return "agent-pdf-ok"

    result = await run_with_scu_auth_retry(op, cfg, headed=False, auto_login=True)
    assert result == "agent-pdf-ok"
    mock_login.assert_awaited_once()


async def test_run_with_scu_auth_retry_recovers_midflight_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    cfg.ensure_data_dir()
    cfg.storage_state_path.write_text('{"cookies": []}', encoding="utf-8")

    monkeypatch.setattr(auth, "is_interactive", lambda: True)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=True))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(auth, "auth_login", mock_login)

    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ScuAuthRequiredError("SCU WebVPN session expired mid-flight.")
        return "recovered-ok"

    result = await run_with_scu_auth_retry(op, cfg, headed=False, auto_login=True)
    assert result == "recovered-ok"
    assert calls == 2
    mock_login.assert_awaited_once()
    assert mock_login.await_args.kwargs["skip_if_authenticated"] is False


async def test_run_with_scu_auth_retry_respects_no_auto_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "http_sso_renew", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(auth, "auth_login", mock_login)

    async def op() -> str:
        return "should-not-run"

    with pytest.raises(ScuAuthRequiredError):
        await run_with_scu_auth_retry(op, cfg, headed=False, auto_login=False)

    mock_login.assert_not_awaited()


async def test_run_with_scu_auth_retry_avoids_repeat_login_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    monkeypatch.setattr(auth, "is_interactive", lambda: True)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "http_sso_renew", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(auth, "auth_login", mock_login)

    async def failing_op() -> str:
        raise ScuAuthRequiredError("Still unauthenticated")

    with pytest.raises(ScuAuthRequiredError):
        await run_with_scu_auth_retry(failing_op, cfg, headed=False, auto_login=True)

    mock_login.assert_awaited_once()


def test_install_and_uninstall_global_skill(tmp_path: Path) -> None:
    src = locate_bundled_skill_dir()
    assert (src / "SKILL.md").is_file()

    # Pre-seed an unmanaged directory: it must be backed up, never destroyed.
    stale_dir = tmp_path / ".agents" / "skills" / SKILL_NAME
    stale_dir.mkdir(parents=True)
    (stale_dir / "stale.txt").write_text("old", encoding="utf-8")

    res = install_global_skill(home=tmp_path)
    assert res["skill"] == SKILL_NAME
    assert len(res["targets"]) == 1
    first = next(t for t in res["targets"] if t["path"] == str(stale_dir))
    assert first["status"] == "installed_with_backup"
    assert Path(first["backup"], "stale.txt").read_text(encoding="utf-8") == "old"

    skill_dir = tmp_path / ".agents" / "skills" / SKILL_NAME
    skill_text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert (skill_dir / "SKILL.md").is_file()
    assert not (skill_dir / "references").exists()
    assert "--names" in skill_text
    assert "--carsi" in skill_text
    assert "sequentially" in skill_text.lower()
    assert "cloakbrowser" not in skill_text.lower()
    assert (skill_dir / ".scu-litget-install.json").is_file()
    assert not (tmp_path / ".gemini" / "config" / "skills" / SKILL_NAME).exists()
    assert not (tmp_path / ".claude" / "skills" / SKILL_NAME).exists()
    assert not (tmp_path / ".codex" / "skills" / SKILL_NAME).exists()

    # Legacy `literature-retrieval` managed copy (including v0.2 markerless signature) is cleaned up on install.
    legacy_dir = tmp_path / ".gemini" / "config" / "skills" / "literature-retrieval"
    (legacy_dir / "references").mkdir(parents=True)
    (legacy_dir / "SKILL.md").write_text("Use litget with Sichuan University WebVPN", encoding="utf-8")
    (legacy_dir / "references" / "cli-and-publishers.md").write_text("# ref", encoding="utf-8")
    install_global_skill(home=tmp_path)
    assert not legacy_dir.exists()

    # After `uv tool upgrade`, an older `.scu-litget-install.json` version triggers automatic refresh.
    from scu_litget.setup_env import ensure_managed_skill_up_to_date

    (skill_dir / ".scu-litget-install.json").write_text('{"app":"scu-litget","version":"0.4.0"}', encoding="utf-8")
    (skill_dir / "SKILL.md").write_text("outdated", encoding="utf-8")
    assert ensure_managed_skill_up_to_date(home=tmp_path) is True
    assert "scu-litget" in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert ensure_managed_skill_up_to_date(home=tmp_path) is False

    removed_res = uninstall_global_skill(home=tmp_path)
    assert len(removed_res["removed"]) == 1
    assert removed_res["skipped"] == []
    assert not skill_dir.exists()

    # A user-authored directory without our marker is never removed by uninstall.
    user_dir = tmp_path / ".agents" / "skills" / SKILL_NAME
    user_dir.mkdir(parents=True)
    (user_dir / "hand-written.md").write_text("keep", encoding="utf-8")
    skipped_res = uninstall_global_skill(home=tmp_path)
    assert str(user_dir) in skipped_res["skipped"]
    assert (user_dir / "hand-written.md").is_file()


def test_cli_parser_supports_new_commands_and_flags() -> None:
    parser = build_parser()

    args_setup = parser.parse_args(["setup", "--login", "--compact"])
    assert args_setup.command == "setup"
    assert args_setup.login is True
    assert args_setup.compact is True

    args_pdf = parser.parse_args(["pdf", "10.1038/s41586-020-2649-2", "--no-auto-login"])
    assert args_pdf.command == "pdf"
    assert args_pdf.no_auto_login is True

    args_auth = parser.parse_args(["auth", "status", "--renew"])
    assert args_auth.command == "auth"
    assert args_auth.auth_action == "status"
    assert args_auth.renew is True

    args_doc = parser.parse_args(["doctor", "--compact"])
    assert args_doc.command == "doctor"
    assert args_doc.compact is True

    args_uninstall = parser.parse_args(["uninstall", "--purge", "--yes", "--keep-env"])
    assert args_uninstall.command == "uninstall"
    assert args_uninstall.purge is True and args_uninstall.yes is True and args_uninstall.keep_env is True

    args_update = parser.parse_args(["update", "--local", ".", "--browser", "skip", "--no-init", "--compact"])
    assert args_update.command == "update"
    assert args_update.local == "."
    assert args_update.browser == "skip"
    assert args_update.no_init is True
    assert args_update.compact is True

    args_upgrade = parser.parse_args(["upgrade", "--remote", "--compact"])
    assert args_upgrade.command == "upgrade"
    assert args_upgrade.remote is True


async def test_uninstall_removes_credentials_by_default_and_keep_config_preserves_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(
        config_dir=tmp_path / "roaming" / "scu-litget",
        data_dir=tmp_path / "local" / "scu-litget",
        default_output_dir=tmp_path / "downloads",
    )
    assert cfg.save_credentials("2024001", "pw")
    cfg.ensure_data_dir()
    cfg.browser_cache_dir.mkdir(parents=True, exist_ok=True)
    cfg.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    cfg.storage_state_path.write_text('{"cookies": []}', encoding="utf-8")

    # Seed a leftover legacy `scu-lit` owned directory alongside `scu-litget`
    legacy_data = tmp_path / "local" / "scu-lit"
    legacy_data.mkdir(parents=True, exist_ok=True)
    (legacy_data / "installation.json").write_text('{"app":"scu-lit"}', encoding="utf-8")

    monkeypatch.setattr(cli.AppConfig, "load", classmethod(lambda cls: cfg))
    monkeypatch.setattr(cli, "uninstall_global_skill", lambda **kwargs: {"removed": []})
    monkeypatch.setattr(
        cli,
        "uninstall_uv_tool_env",
        lambda: {"status": "uninstalled", "removed_packages": ["scu-litget"]},
    )

    payload, code = await cli._cmd_uninstall(
        SimpleNamespace(keep_config=True, keep_env=True, purge=False, yes=True)
    )
    assert code == 0 and payload["ok"] is True
    assert payload["data"]["uv_tool"]["status"] == "kept"
    assert cfg.config_path.is_file()
    assert cfg.credentials() is not None
    assert not cfg.browser_cache_dir.exists()
    assert cfg.browser_profile_dir.is_dir()
    assert legacy_data.is_dir()

    payload, code = await cli._cmd_uninstall(
        SimpleNamespace(keep_config=False, keep_env=False, purge=False, yes=True)
    )
    assert code == 0 and payload["ok"] is True
    assert payload["data"]["uv_tool"]["status"] == "uninstalled"
    assert "next" not in payload["data"]
    assert not cfg.config_path.exists()
    assert not cfg.data_dir.exists()
    assert not legacy_data.exists()


def test_resolve_update_target_preserves_editable_and_supports_overrides(tmp_path: Path) -> None:
    tool_dir = tmp_path / "tools"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True)
    (repo_dir / "pyproject.toml").write_text('[project]\nname = "scu-litget"\n', encoding="utf-8")

    receipt_dir = tool_dir / "scu-litget"
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "uv-receipt.toml").write_text(
        f'[tool]\nrequirements = [{{ name = "scu-litget", editable = "{repo_dir.as_posix()}" }}]\n',
        encoding="utf-8",
    )

    args_ed, meta_ed = resolve_update_target(tool_dir)
    assert args_ed == ["--editable", str(repo_dir)]
    assert meta_ed["editable"] is True

    args_remote, meta_remote = resolve_update_target(tool_dir, remote=True)
    assert args_remote == [DEFAULT_INSTALL_SPEC]
    assert meta_remote["editable"] is False

    args_local, meta_local = resolve_update_target(tool_dir, local_path=str(repo_dir))
    assert args_local == ["--editable", str(repo_dir.resolve())]
    assert meta_local["editable"] is True

    # Legacy `scu-lit.git` receipt is transparently migrated to the new `scu-litget.git` repo URL.
    (receipt_dir / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "scu-litget", git = "https://github.com/refined-fish/scu-lit.git" }]\n',
        encoding="utf-8",
    )
    args_migrated, meta_migrated = resolve_update_target(tool_dir)
    assert args_migrated == ["git+https://github.com/refined-fish/scu-litget.git"]
    assert meta_migrated["source"] == DEFAULT_INSTALL_SPEC

    with pytest.raises(ValueError):
        resolve_update_target(tool_dir, local_path=str(tmp_path / "missing"))

    with pytest.raises(ValueError):
        resolve_update_target(tool_dir, remote=True, source="git+https://example.com/x.git")


def test_self_update_cli_runs_uv_reinstall_and_syncs_via_new_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scu_litget import setup_env

    tool_dir = tmp_path / "tools"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    exe_name = "scu-litget.exe" if setup_env.os.name == "nt" else "scu-litget"
    fake_cli = bin_dir / exe_name
    fake_cli.write_bytes(b"shim")

    monkeypatch.setattr(setup_env, "find_uv_binary", lambda: "uv")
    monkeypatch.setattr(setup_env, "uv_tool_dirs", lambda _uv: (tool_dir, bin_dir))
    monkeypatch.setattr(setup_env, "_evacuate_windows_tool_locks", lambda _t, _b: ([], []))
    monkeypatch.setattr(setup_env, "_cleanup_windows_stage_dirs", lambda _s: None)

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs):
        calls.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "setup":
            return SimpleNamespace(
                returncode=0,
                stdout='{"ok":true,"data":{"doctor":{"version":"0.6.0"},"skill_install":{"skill":"scu-litget"}}}',
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(setup_env.subprocess, "run", _fake_run)

    payload, code = self_update_cli(browser="skip", no_init=True)
    assert code == 0 and payload["ok"] is True
    assert payload["data"]["current_version"] == "0.6.0"
    assert payload["data"]["uv_reinstalled"] is True
    assert ["uv", "tool", "install", "--python", "3.12", "--force", "--reinstall", DEFAULT_INSTALL_SPEC] in calls
    assert [str(fake_cli), "setup", "--browser", "skip", "--compact", "--no-init"] in calls


def test_self_update_cli_rolls_back_windows_locks_on_uv_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scu_litget import setup_env

    orig = tmp_path / "bin" / "scu-litget.exe"
    staged = tmp_path / "stage" / "0_scu-litget.exe"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"original-exe")

    monkeypatch.setattr(setup_env, "find_uv_binary", lambda: "uv")
    monkeypatch.setattr(setup_env, "uv_tool_dirs", lambda _uv: (tmp_path / "tools", tmp_path / "bin"))
    monkeypatch.setattr(setup_env, "_evacuate_windows_tool_locks", lambda _t, _b: ([(orig, staged)], []))
    monkeypatch.setattr(setup_env, "_cleanup_windows_stage_dirs", lambda _s: None)

    def _fail_install(cmd: list[str], **kwargs):
        if cmd[:3] == ["uv", "tool", "install"]:
            return SimpleNamespace(returncode=2, stdout="", stderr="network timeout")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(setup_env.subprocess, "run", _fail_install)

    payload, code = self_update_cli()
    assert code == 5 and payload["ok"] is False
    assert payload["error"]["kind"] == "update_failed"
    assert orig.is_file() and orig.read_bytes() == b"original-exe"


def test_uninstall_uv_tool_env_handles_installed_and_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scu_litget import setup_env

    monkeypatch.setattr(setup_env, "find_uv_binary", lambda: "uv")
    monkeypatch.setattr(setup_env, "uv_tool_dirs", lambda _uv: (tmp_path / "tools", tmp_path / "bin"))
    monkeypatch.setattr(setup_env, "_evacuate_windows_tool_locks", lambda _t, _b: ([], []))
    monkeypatch.setattr(setup_env, "_cleanup_windows_stage_dirs", lambda _s: None)

    monkeypatch.setattr(
        setup_env.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(
            returncode=0 if cmd[-1] == "scu-litget" else 1,
            stdout="",
            stderr="Uninstalled 1 executable" if cmd[-1] == "scu-litget" else "Nothing to uninstall",
        ),
    )
    res = uninstall_uv_tool_env()
    assert res == {"status": "uninstalled", "removed_packages": ["scu-litget"]}

    monkeypatch.setattr(
        setup_env.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=2, stdout="", stderr="error: `scu-litget` is not installed"),
    )
    res_missing = uninstall_uv_tool_env()
    assert res_missing == {"status": "not_installed", "removed_packages": []}


def test_only_bootstrap_install_scripts_remain() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    scripts_dir = repo_root / "scripts"
    assert (scripts_dir / "install.ps1").is_file()
    assert (scripts_dir / "install.sh").is_file()
    for removed_name in ("update.ps1", "update.sh", "uninstall.ps1", "uninstall.sh"):
        assert not (scripts_dir / removed_name).exists()


def test_cli_startup_does_not_eagerly_import_pymupdf() -> None:
    """Prevent Windows zipapp entrypoint handle lock caused by eager pymupdf_layout import."""
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-c", "import sys, scu_litget.cli; assert 'pymupdf' not in sys.modules"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
