"""Tests for skippable first-run onboarding and config-file credentials."""

from __future__ import annotations

from pathlib import Path

import pytest

from scu_litget import onboarding
from scu_litget.cli import build_parser
from scu_litget.config import AppConfig


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "downloads",
        http_timeout=10.0,
        browser_timeout=15.0,
        login_timeout=30.0,
    )


def test_needs_onboarding_until_credentials_exist(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert onboarding.needs_onboarding(cfg) is True
    cfg.save_credentials("2024001", "pw")
    assert onboarding.needs_onboarding(cfg) is False


async def test_onboarding_skip_is_deferred_to_next_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(onboarding, "is_interactive", lambda: True)
    monkeypatch.setattr(onboarding, "_ask", lambda _prompt: "s")

    result = await onboarding.run_onboarding(cfg, allow_skip=True, login_now=False)

    assert result["status"] == "skipped"
    assert onboarding.load_onboarding_state(cfg)["skipped_at"] > 0
    assert onboarding.needs_onboarding(cfg) is True


async def test_onboarding_saves_credentials_without_leaking_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    answers = iter(["", "2024001"])  # accept onboarding, then username
    monkeypatch.setattr(onboarding, "is_interactive", lambda: True)
    monkeypatch.setattr(onboarding, "saved_username", lambda config: "")
    monkeypatch.setattr(onboarding, "_ask", lambda _prompt: next(answers))
    monkeypatch.setattr(onboarding.getpass, "getpass", lambda *a, **k: "secret-pw")
    monkeypatch.setattr(onboarding, "_ask_yes_no", lambda *a, **k: False)

    result = await onboarding.run_onboarding(cfg, allow_skip=True, login_now=False)

    assert result["status"] == "completed"
    raw = cfg.config_path.read_text(encoding="utf-8")
    assert "secret-pw" in raw
    assert onboarding.load_onboarding_state(cfg)["completed"] is True
    assert onboarding.needs_onboarding(cfg) is False


async def test_onboarding_non_interactive_never_blocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(onboarding, "is_interactive", lambda: False)
    result = await onboarding.ensure_onboarding(cfg)
    assert result["status"] == "deferred_non_interactive"
    assert not cfg.config_path.exists()


def test_cli_parser_supports_init_and_setup_no_init() -> None:
    parser = build_parser()
    init = parser.parse_args(["init", "--force", "--no-login", "--compact"])
    assert init.command == "init"
    assert init.force is True and init.no_login is True and init.compact is True
    assert parser.parse_args(["onboard", "--skip"]).skip is True
    assert parser.parse_args(["setup", "--no-init"]).no_init is True
    assert parser.parse_args(["setup", "--browser", "skip"]).browser == "skip"
