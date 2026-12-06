"""Tests for config paths, environment checks, and CloakBrowser-only browser context."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scu_litget import browser_auth, environment, session_store
from scu_litget.config import AppConfig, mask_username
from scu_litget.errors import (
    BrowserBusyError,
    BrowserUnavailableError,
    HumanVerificationRequiredError,
    ScuAuthRequiredError,
)


def _cfg(tmp_path: Path, **overrides: object) -> AppConfig:
    params: dict[str, object] = dict(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "downloads",
        http_timeout=10.0,
        browser_timeout=15.0,
        login_timeout=30.0,
    )
    params.update(overrides)
    return AppConfig(**params)  # type: ignore[arg-type]


def test_config_paths_and_public_dict(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, username="2024001", password="secret", credential_source="config")
    public = cfg.public_dict()
    assert "secret" not in str(public)
    assert public["account"]["username"] == "20***01"
    assert "2024001" not in str(public)
    assert cfg.config_path == tmp_path / "config" / "config.json"
    assert cfg.browser_cache_dir == tmp_path / "data" / "browser" / "cloakbrowser"


def test_mask_username() -> None:
    assert mask_username("2026224035056") == "2026****5056"
    assert mask_username("2024001") == "20***01"
    assert mask_username("") == ""
    assert "2026224035056" not in mask_username("2026224035056")


def test_has_gui_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITGET_GUI", "0")
    assert environment.has_gui() is False
    monkeypatch.setenv("LITGET_GUI", "1")
    assert environment.has_gui() is True


def test_linux_library_hints_are_nonempty_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(environment.sys, "platform", "linux")
    hints = environment.linux_library_hints()
    assert "libnss3" in hints
    assert "fonts-noto-cjk" in hints


def test_install_hints_include_cloakbrowser() -> None:
    hints = environment.install_hints()
    assert any("cloakbrowser install" in h for h in hints)


async def test_check_webvpn_session_uses_short_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_data_dir()
    cfg.storage_state_path.write_text('{"cookies": []}', encoding="utf-8")
    calls = 0

    class _Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    def _factory(*args: object, **kwargs: object) -> _Client:
        nonlocal calls
        calls += 1
        return _Client()

    monkeypatch.setattr(session_store, "session_client", _factory)
    monkeypatch.setattr(session_store, "webvpn_session_alive", AsyncMock(return_value=False))

    assert await session_store.check_webvpn_session(cfg) is False
    assert await session_store.check_webvpn_session(cfg) is False
    assert calls == 1
    assert cfg.session_check_path.is_file()


async def test_detect_challenge_gate_none_for_normal_page() -> None:
    page = SimpleNamespace(
        url="https://example.org/article",
        title=AsyncMock(return_value="Normal article"),
        content=AsyncMock(return_value="<html><body>Full text</body></html>"),
    )
    assert await browser_auth.detect_challenge_gate(page) is None


async def test_ensure_no_gate_browser_waits_then_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scu_litget import institutional

    cfg = _cfg(tmp_path, challenge_wait_sec=0)
    gate = {"kind": "human_verification_required", "reason": "cloudflare_challenge", "message": "challenge"}
    monkeypatch.setattr(browser_auth, "detect_challenge_gate", AsyncMock(return_value=gate))
    page = SimpleNamespace(url="https://example.org/article")
    with pytest.raises(HumanVerificationRequiredError):
        await institutional.ensure_no_gate_browser(page, headed=False, config=cfg)


async def test_ensure_no_gate_browser_auth_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scu_litget import institutional

    cfg = _cfg(tmp_path, challenge_wait_sec=0)
    gate = {"kind": "scu_auth_required", "reason": "webvpn_login_redirect", "message": "login"}
    monkeypatch.setattr(browser_auth, "detect_challenge_gate", AsyncMock(return_value=gate))
    page = SimpleNamespace(url="https://webvpn.scu.edu.cn/auth/login")
    with pytest.raises(ScuAuthRequiredError):
        await institutional.ensure_no_gate_browser(page, headed=False, config=cfg)


async def test_open_browser_context_without_cloakbrowser_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(browser_auth, "cloakbrowser_available", lambda: False)
    # Force the import failure path; report a clear install hint.
    monkeypatch.setitem(__import__("sys").modules, "cloakbrowser", None)
    with pytest.raises(BrowserUnavailableError):
        async with browser_auth.open_browser_context(cfg):
            pass


async def test_open_browser_context_without_kernel_raises_install_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    fake = SimpleNamespace(binary_info=lambda: {"installed": False}, launch_persistent_context_async=AsyncMock())
    monkeypatch.setitem(sys.modules, "cloakbrowser", fake)
    with pytest.raises(BrowserUnavailableError) as exc:
        async with browser_auth.open_browser_context(cfg):
            pass
    assert "cloakbrowser install" in str(exc.value)


async def test_open_browser_context_uses_cloakbrowser_persistent_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    page = SimpleNamespace(url="https://example.org")
    context = SimpleNamespace(
        pages=[page],
        add_cookies=AsyncMock(),
        storage_state=AsyncMock(return_value={"cookies": []}),
        close=AsyncMock(),
    )
    launch = AsyncMock(return_value=context)
    monkeypatch.setitem(sys.modules, "cloakbrowser", SimpleNamespace(launch_persistent_context_async=launch))

    async with browser_auth.open_browser_context(cfg) as (got_context, got_page):
        assert got_context is context
        assert got_page is page

    launch.assert_awaited_once()
    kwargs = launch.await_args.kwargs
    assert kwargs["headless"] is True
    assert kwargs["locale"] == "zh-CN"
    assert kwargs["user_data_dir"] == str(cfg.browser_profile_dir)
    context.close.assert_awaited_once()
    assert (cfg.browser_profile_dir.parent).is_dir()


async def test_open_browser_context_lock_timeout_raises_browser_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filelock import Timeout

    cfg = _cfg(tmp_path)
    fake_cloak = SimpleNamespace(
        binary_info=lambda: {"installed": True},
        launch_persistent_context_async=AsyncMock(),
    )
    monkeypatch.setitem(sys.modules, "cloakbrowser", fake_cloak)

    class _BusyLock:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def acquire(self) -> None:
            raise Timeout("profile.lock")

        def release(self) -> None:
            pass

    monkeypatch.setattr(browser_auth, "FileLock", _BusyLock)
    with pytest.raises(BrowserBusyError) as exc:
        async with browser_auth.open_browser_context(cfg):
            pass
    assert "scu-litget" in str(exc.value)
    assert "另一个 litget" not in str(exc.value)
