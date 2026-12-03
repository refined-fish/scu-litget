"""Unit tests for on-demand auto-login recovery, global skill installation, and CLI flags."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scu_lit import browser_auth
from scu_lit.browser_auth import ScuAuthRequiredError, run_with_scu_auth_retry
from scu_lit.cli import build_parser
from scu_lit.config import AppConfig
from scu_lit.setup_env import (
    SKILL_NAME,
    install_global_skill,
    locate_bundled_skill_dir,
    uninstall_global_skill,
)


def _make_test_config(tmp_path: Path, *, auto_login: bool = True) -> AppConfig:
    data_dir = tmp_path / "data"
    return AppConfig(
        data_dir=data_dir,
        browser_profile_dir=data_dir / "browser-profile",
        storage_state_path=data_dir / "storage_state.json",
        storage_lock_path=data_dir / "storage_state.json.lock",
        login_lock_path=data_dir / "auth_login.lock",
        site_list_cache_path=data_dir / "site_list_cache.json",
        acl_cache_path=data_dir / "acl_cache.json",
        default_output_dir=tmp_path / "downloads",
        http_timeout=10.0,
        browser_timeout=15.0,
        login_timeout=30.0,
        unpaywall_email="",
        openalex_api_key="",
        ncbi_api_key="",
        auto_login=auto_login,
    )


async def test_run_with_scu_auth_retry_auto_logins_when_missing_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    monkeypatch.setattr(browser_auth, "_check_webvpn_session_via_httpx", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(browser_auth, "auth_login", mock_login)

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


async def test_run_with_scu_auth_retry_recovers_midflight_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    cfg.ensure_data_dir()
    cfg.storage_state_path.write_text('{"cookies": []}', encoding="utf-8")

    monkeypatch.setattr(browser_auth, "_check_webvpn_session_via_httpx", AsyncMock(return_value=True))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(browser_auth, "auth_login", mock_login)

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
    monkeypatch.setattr(browser_auth, "_check_webvpn_session_via_httpx", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(browser_auth, "auth_login", mock_login)

    async def op() -> str:
        return "should-not-run"

    with pytest.raises(ScuAuthRequiredError):
        await run_with_scu_auth_retry(op, cfg, headed=False, auto_login=False)

    mock_login.assert_not_awaited()


async def test_run_with_scu_auth_retry_avoids_repeat_login_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_test_config(tmp_path, auto_login=True)
    monkeypatch.setattr(browser_auth, "_check_webvpn_session_via_httpx", AsyncMock(return_value=False))
    mock_login = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(browser_auth, "auth_login", mock_login)

    async def failing_op() -> str:
        raise ScuAuthRequiredError("Still unauthenticated")

    with pytest.raises(ScuAuthRequiredError):
        await run_with_scu_auth_retry(failing_op, cfg, headed=False, auto_login=True)

    mock_login.assert_awaited_once()


def test_install_and_uninstall_global_skill(tmp_path: Path) -> None:
    src = locate_bundled_skill_dir()
    assert (src / "SKILL.md").is_file()

    # Pre-seed an older file to ensure clean replacement
    stale_dir = tmp_path / ".agents" / "skills" / SKILL_NAME
    stale_dir.mkdir(parents=True)
    (stale_dir / "stale.txt").write_text("old", encoding="utf-8")

    res = install_global_skill(home=tmp_path, include_claude=True, include_codex=True)
    assert res["skill"] == SKILL_NAME
    assert len(res["targets"]) == 4

    for rel in (
        ".agents/skills",
        ".gemini/config/skills",
        ".claude/skills",
        ".codex/skills",
    ):
        skill_dir = tmp_path / rel / SKILL_NAME
        assert (skill_dir / "SKILL.md").is_file()
        assert (skill_dir / "references" / "cli-and-publishers.md").is_file()

    assert not (stale_dir / "stale.txt").exists()

    removed_res = uninstall_global_skill(home=tmp_path)
    assert len(removed_res["removed"]) == 4
    for rel in (
        ".agents/skills",
        ".gemini/config/skills",
        ".claude/skills",
        ".codex/skills",
    ):
        assert not (tmp_path / rel / SKILL_NAME).exists()


def test_cli_parser_supports_new_commands_and_flags() -> None:
    parser = build_parser()

    args_setup = parser.parse_args(["setup", "--login", "--claude", "--codex", "--compact"])
    assert args_setup.command == "setup"
    assert args_setup.login is True
    assert args_setup.claude is True
    assert args_setup.codex is True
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
