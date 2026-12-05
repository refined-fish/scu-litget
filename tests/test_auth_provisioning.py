"""Tests for config-file credentials, cold-start auto-login guards, and terminal protocol."""

from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from filelock import FileLock

from scu_litget import auth, sm2, terminal_auth
from scu_litget.cli import _read_password, build_parser
from scu_litget.config import AppConfig, Credentials
from scu_litget.errors import ScuAuthRequiredError
from scu_litget.terminal_auth import TerminalLoginError, _resolve_credentials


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


# --------------------------------------------------------------------------- config credentials


def test_config_saves_and_deletes_credentials(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert cfg.save_credentials(" 2024001 ", "pw-secret") is True
    raw = json.loads(cfg.config_path.read_text(encoding="utf-8"))
    assert raw["account"] == {"username": "2024001", "password": "pw-secret"}
    assert cfg.credential_status()["saved"] is True
    assert "*" in cfg.credential_status()["username"]
    assert cfg.credentials() == Credentials("2024001", "pw-secret", "config")

    assert cfg.delete_credentials() is True
    raw2 = json.loads(cfg.config_path.read_text(encoding="utf-8"))
    assert raw2["account"] == {"username": "", "password": ""}


def test_config_load_prefers_env_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITGET_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("LITGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LITGET_SCU_USERNAME", "env-user")
    monkeypatch.setenv("LITGET_SCU_PASSWORD", "env-pass")
    cfg = AppConfig.load()
    assert cfg.username == "env-user"
    assert cfg.password == "env-pass"
    assert cfg.credential_source == "env"


def test_config_malformed_file_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text("{bad json", encoding="utf-8")
    monkeypatch.setenv("LITGET_CONFIG_DIR", str(config_dir))
    cfg = AppConfig.load()
    assert cfg.config_error


# --------------------------------------------------------------------------- credential resolution


def test_resolve_credentials_provided_config_and_missing() -> None:
    saved = Credentials("2024001", "saved-pw", "config")

    provided = _resolve_credentials(None, "typed-pw", saved, interactive=False, config_username="2024001")
    assert (provided.username, provided.password, provided.source, provided.typed) == (
        "2024001",
        "typed-pw",
        "provided",
        False,
    )

    reused = _resolve_credentials("2024001", None, saved, interactive=False)
    assert reused.source == "config" and reused.password == "saved-pw"

    with pytest.raises(ScuAuthRequiredError) as missing:
        _resolve_credentials(None, None, None, interactive=False)
    assert missing.value.reason == "credentials_missing"

    with pytest.raises(ScuAuthRequiredError) as no_user:
        _resolve_credentials(None, "pw", None, interactive=False)
    assert no_user.value.reason == "username_required"

    with pytest.raises(TerminalLoginError) as empty_pw:
        _resolve_credentials("2024001", "", saved, interactive=False)
    assert empty_pw.value.reason == "password_required"


# --------------------------------------------------------------------------- auth save / cooldown


def test_auth_save_writes_config(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    res = auth.auth_save_credentials(" 2024001 ", "pw-secret", config=cfg)
    assert res["saved"] is True
    assert res["username"] == "20***01"
    assert "*" in res["username"]
    assert cfg.credentials() is not None


def test_auth_save_rejects_empty_input(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    with pytest.raises(ValueError):
        auth.auth_save_credentials("", "pw", config=cfg)
    with pytest.raises(ValueError):
        auth.auth_save_credentials("2024001", "", config=cfg)


async def test_auth_login_cooldown_blocks_automatic_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_data_dir()
    (cfg.data_dir / "auth_failure.json").write_text(
        json.dumps({"at": time.time(), "reason": "invalid_credentials"}), encoding="utf-8"
    )
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "http_sso_renew", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "is_interactive", lambda: False)
    term = AsyncMock(return_value={"authenticated": True, "cached_sites_count": 1})
    monkeypatch.setattr(auth, "terminal_login", term)

    with pytest.raises(ScuAuthRequiredError) as blocked:
        await auth.auth_login(cfg)
    assert blocked.value.reason == "credentials_rejected_recently"
    assert blocked.value.retry_after and blocked.value.retry_after > 0
    term.assert_not_awaited()

    res = await auth.auth_login(cfg, username="2024001", password="fresh-pw")
    assert res["authenticated"] is True
    term.assert_awaited_once()
    assert term.await_args.kwargs["password"] == "fresh-pw"
    assert auth.auth_failure_status(cfg) is None


async def test_auth_login_records_rejection_for_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(auth, "check_webvpn_session", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "http_sso_renew", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "is_interactive", lambda: True)
    term = AsyncMock(side_effect=TerminalLoginError("bad password", reason="invalid_credentials"))
    monkeypatch.setattr(auth, "terminal_login", term)

    with pytest.raises(TerminalLoginError):
        await auth.auth_login(cfg, username="2024001")

    status = auth.auth_failure_status(cfg)
    assert status is not None and status["reason"] == "invalid_credentials"
    assert status["cooldown_remaining_sec"] > 0


async def test_auth_login_lock_timeout_is_reported(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.ensure_data_dir()
    held = FileLock(str(cfg.login_lock_path))
    held.acquire()
    try:
        with pytest.raises(ScuAuthRequiredError) as busy:
            await auth.auth_login(cfg, timeout_sec=0.1)
        assert busy.value.reason == "login_busy"
    finally:
        held.release()


# --------------------------------------------------------------------------- CLI / stdin


def test_cli_auth_and_setup_flags() -> None:
    parser = build_parser()
    saved = parser.parse_args(["auth", "save", "--username", "2024001", "--password-stdin"])
    assert saved.auth_action == "save" and saved.password_stdin is True

    login_save = parser.parse_args(["auth", "login", "--username", "2024001", "--password-stdin", "--save"])
    assert login_save.save is True and login_save.password_stdin is True

    assert parser.parse_args(["auth", "login", "--no-save"]).save is False
    assert parser.parse_args(["pdf", "10.1/x", "--headed"]).headed is True
    with pytest.raises(SystemExit):
        parser.parse_args(["pdf", "10.1/x", "--force-institution"])
    assert parser.parse_args(["uninstall", "--purge"]).purge is True


def test_read_password_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("pw-from-pipe\n"))
    args = argparse.Namespace(password_stdin=True)
    assert _read_password(args) == "pw-from-pipe"


def test_read_password_requires_stdin_when_not_a_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    args = argparse.Namespace(password_stdin=False)
    with pytest.raises(ValueError):
        _read_password(args)


def test_auth_hint_covers_machine_readable_reasons(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert "验证码" in auth.auth_hint(cfg, "captcha_required")
    assert "config.json" in auth.auth_hint(cfg, "invalid_credentials")
    assert "冷却" in auth.auth_hint(cfg, "credentials_rejected_recently")
    assert "scu-litget auth login" in auth.auth_hint(cfg, "two_factor_required")


# --------------------------------------------------------------------------- terminal login protocol


class _FakeResponse:
    def __init__(
        self,
        url: str,
        *,
        text: str = "",
        payload: object | None = None,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = httpx.URL(url)
        self.text = text
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("no JSON payload")
        return self._payload


class _FakeClient:
    def __init__(
        self,
        *,
        get_routes: list[tuple[str, _FakeResponse | list[_FakeResponse]]],
        post_routes: list[tuple[str, _FakeResponse | list[_FakeResponse]]],
    ) -> None:
        self.get_routes = get_routes
        self.post_routes = post_routes
        self.get_calls: list[str] = []
        self.post_calls: list[str] = []
        self.post_bodies: list[dict[str, object]] = []
        self.cookies = httpx.Cookies()

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def get(self, url: object, **kwargs: object) -> _FakeResponse:
        text = str(url)
        self.get_calls.append(text)
        for prefix, response in self.get_routes:
            if text.startswith(prefix):
                if isinstance(response, list):
                    return response.pop(0) if len(response) > 1 else response[0]
                return response
        raise AssertionError(f"unexpected GET {text}")

    async def post(self, url: object, **kwargs: object) -> _FakeResponse:
        text = str(url)
        self.post_calls.append(text)
        body = kwargs.get("json")
        if body is None and isinstance(kwargs.get("content"), (bytes, bytearray)):
            try:
                parsed = json.loads(kwargs["content"].decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                body = None
        if isinstance(body, dict):
            self.post_bodies.append(body)
        for prefix, response in self.post_routes:
            if text.startswith(prefix):
                if isinstance(response, list):
                    return response.pop(0) if len(response) > 1 else response[0]
                return response
        raise AssertionError(f"unexpected POST {text}")


def _login_routes(pre: dict[str, object]) -> tuple[str, list[tuple[str, _FakeResponse]], list[tuple[str, _FakeResponse]]]:
    login_url = "https://id.scu.edu.cn/login?sp_code=SPCODE&application_key=APPKEY"
    origin = "https://id.scu.edu.cn"
    gets = [
        (login_url, _FakeResponse(login_url, text="sp_code=SPCODE&application_key=APPKEY")),
        (
            f"{origin}/frontend/login",
            _FakeResponse(f"{origin}/frontend/login", text='client_id: "CID", instanceId: "scdx"'),
        ),
        (
            f"{origin}/api/public/bff/v1.2/pre_frontend_login",
            _FakeResponse(f"{origin}/api/public/bff/v1.2/pre_frontend_login", payload=pre),
        ),
    ]
    return login_url, gets, []


def _sm2_key_route() -> tuple[str, _FakeResponse]:
    origin = "https://id.scu.edu.cn"
    pub = base64.b64encode(sm2.public_key_for(424242)).decode()
    return (
        f"{origin}/api/public/bff/v1.2/sm2_key",
        _FakeResponse(
            f"{origin}/api/public/bff/v1.2/sm2_key",
            payload={"data": {"publicKey": pub, "code": "sm2-code"}},
        ),
    )


async def test_terminal_login_captcha_required_fails_before_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": True}})
    gets.append(
        (
            f"{origin}/api/public/bff/v1.2/one_time_login/captcha",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/one_time_login/captcha",
                payload={"data": {"captcha": base64.b64encode(b"png").decode(), "code": "cap-code"}},
            ),
        )
    )
    fake = _FakeClient(get_routes=gets, post_routes=[_sm2_key_route()])
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(
        terminal_auth, "_start_cas", AsyncMock(return_value=("ext", "https://webvpn.scu.edu.cn/callback/cas/ext", login_url))
    )
    monkeypatch.setattr(terminal_auth.captcha_ocr, "solve_captcha", lambda png: "")

    with pytest.raises(ScuAuthRequiredError) as exc:
        await terminal_auth.terminal_login(cfg, username="2024001", password="secret", interactive=False)

    assert exc.value.reason == "captcha_required"
    assert not any("rest_token" in call for call in fake.post_calls)


async def test_terminal_login_uses_ocr_and_saves_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": True}})
    gets.extend(
        [
            (
                f"{origin}/api/public/bff/v1.2/one_time_login/captcha",
                _FakeResponse(
                    f"{origin}/api/public/bff/v1.2/one_time_login/captcha",
                    payload={"data": {"captcha": base64.b64encode(b"png").decode(), "code": "cap-code"}},
                ),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/user_setting_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_setting_info", payload={"data": {"user2factor": True}}),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/user_password_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_password_info", payload={"data": {}}),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/sp_logged",
                _FakeResponse(f"{callback}?ticket=ST-1", payload={}),
            ),
        ]
    )
    posts = [
        _sm2_key_route(),
        (
            f"{origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/rest_token",
                payload={"success": True, "data": {"access_token": "access-token"}},
            ),
        ),
        (
            f"{origin}/api/bff/v1.2/commons/session/save",
            _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"code": "200"}),
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(
        terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, login_url))
    )
    monkeypatch.setattr(terminal_auth, "_finish", AsyncMock(return_value=65))
    monkeypatch.setattr(terminal_auth.captcha_ocr, "solve_captcha", lambda png: "abcd")

    result = await terminal_auth.terminal_login(
        cfg, username="2024001", password="secret-pw", interactive=False, save=True
    )

    assert result["authenticated"] is True
    assert result["cached_sites_count"] == 65
    login_bodies = [body for body in fake.post_bodies if body.get("grant_type") == "password"]
    assert login_bodies and login_bodies[0]["cap_text"] == "abcd"
    assert cfg.credentials() is not None
    assert "secret-pw" in cfg.config_path.read_text(encoding="utf-8")


async def test_terminal_login_provided_password_rejected_does_not_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": False}})
    posts = [
        _sm2_key_route(),
        (
            f"{origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/rest_token",
                payload={"code": "400", "data": {"error_description": "invalid_password"}},
            ),
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(
        terminal_auth, "_start_cas", AsyncMock(return_value=("ext", "https://webvpn.scu.edu.cn/callback/cas/ext", login_url))
    )
    prompts: list[object] = []
    monkeypatch.setattr(terminal_auth.getpass, "getpass", lambda *a, **k: prompts.append(a) or "new-password")

    with pytest.raises(TerminalLoginError) as exc:
        await terminal_auth.terminal_login(cfg, username="2024001", password="wrong-password", interactive=True)

    assert exc.value.reason == "invalid_credentials"
    assert prompts == []


async def test_terminal_login_reports_2fa_only_when_ticket_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": False}})
    gets.extend(
        [
            (
                f"{origin}/api/bff/v1.2/commons/user_setting_info",
                _FakeResponse(
                    f"{origin}/api/bff/v1.2/commons/user_setting_info",
                    payload={"data": {"user2factor": True}},
                ),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/user_password_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_password_info", payload={"data": {}}),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/sp_logged",
                _FakeResponse(f"{origin}/frontend/login#/second/auth", text="<html></html>"),
            ),
        ]
    )
    posts = [
        _sm2_key_route(),
        (
            f"{origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/rest_token",
                payload={"success": True, "data": {"access_token": "access-token"}},
            ),
        ),
        (
            f"{origin}/api/bff/v1.2/commons/session/save",
            _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"code": "200"}),
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(
        terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, login_url))
    )

    with pytest.raises(TerminalLoginError) as exc:
        await terminal_auth.terminal_login(cfg, username="2024001", password="secret-pw", interactive=False)

    assert exc.value.reason == "two_factor_required"


async def test_webvpn_finish_detects_need_trigger_tfa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    fake = _FakeClient(
        get_routes=[
            (
                "https://webvpn.scu.edu.cn/api/access/user/info",
                _FakeResponse(
                    "https://webvpn.scu.edu.cn/api/access/user/info",
                    payload={"code": 0, "data": {"needTriggerTFA": True}},
                ),
            ),
        ],
        post_routes=[
            (
                "https://webvpn.scu.edu.cn/api/access/auth/finish",
                _FakeResponse("https://webvpn.scu.edu.cn/api/access/auth/finish", payload={"code": 0}),
            ),
        ],
    )
    monkeypatch.setattr(terminal_auth, "webvpn_session_alive", AsyncMock(return_value=False))

    with pytest.raises(ScuAuthRequiredError) as exc:
        await terminal_auth._finish(fake, cfg, "ext", callback, "ST-1")  # type: ignore[arg-type]

    assert exc.value.reason == "two_factor_required"


async def test_terminal_login_rewrites_webvpn_cas_to_direct_idaas_and_follows_login_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    vpn_origin = "https://https-id-scu-edu-cn-443.webvpn.scu.edu.cn"
    direct_origin = "https://id.scu.edu.cn"
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    vpn_cas_entry = f"{vpn_origin}/enduser/api/application/plugin_cas_apereo/scdxplugin_cas_apereo/login?service={callback}"
    direct_cas_entry = f"{direct_origin}/enduser/api/application/plugin_cas_apereo/scdxplugin_cas_apereo/login?service={callback}"
    gets: list[tuple[str, _FakeResponse | list[_FakeResponse]]] = [
        (direct_cas_entry, _FakeResponse(f"{direct_origin}/login", text="sp_code=abc+def/ghi=&application_key=APPKEY")),
        (
            f"{direct_origin}/frontend/login",
            _FakeResponse(f"{direct_origin}/frontend/login", text='client_id: "CID", instanceId: "scdx"'),
        ),
        (
            f"{direct_origin}/api/public/bff/v1.2/pre_frontend_login",
            _FakeResponse(f"{direct_origin}/api/public/bff/v1.2/pre_frontend_login", payload={"data": {"showCaptcha": False}}),
        ),
        (
            f"{direct_origin}/api/bff/v1.2/commons/user_setting_info",
            _FakeResponse(f"{direct_origin}/api/bff/v1.2/commons/user_setting_info", payload={"data": {"user2factor": True}}),
        ),
        (
            f"{direct_origin}/api/bff/v1.2/commons/user_password_info",
            _FakeResponse(f"{direct_origin}/api/bff/v1.2/commons/user_password_info", payload={"data": {}}),
        ),
        (
            f"{direct_origin}/api/bff/v1.2/commons/sp_logged",
            _FakeResponse(
                f"{direct_origin}/frontend/login#/loginAccess?access_token=secret&sp_success=true"
                "&redirectUrl=https%3A%2F%2Fid.scu.edu.cn%2Fenduser%2Fcas-step2",
                text="<html></html>",
            ),
        ),
        (
            f"{direct_origin}/enduser/cas-step2",
            _FakeResponse("https://webvpn.scu.edu.cn/callback/cas/ext?ticket=ST-99"),
        ),
    ]
    pub = base64.b64encode(sm2.public_key_for(424242)).decode()
    posts: list[tuple[str, _FakeResponse | list[_FakeResponse]]] = [
        (
            f"{direct_origin}/api/public/bff/v1.2/sm2_key",
            _FakeResponse(
                f"{direct_origin}/api/public/bff/v1.2/sm2_key",
                payload={"data": {"publicKey": pub, "code": "sm2-code"}},
            ),
        ),
        (
            f"{direct_origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{direct_origin}/api/public/bff/v1.2/rest_token",
                payload={"success": True, "data": {"access_token": "access-token"}},
            ),
        ),
        (
            f"{direct_origin}/api/bff/v1.2/commons/session/save",
            _FakeResponse(f"{direct_origin}/api/bff/v1.2/commons/session/save", payload={"success": True}),
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(
        terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, vpn_cas_entry))
    )
    finish_mock = AsyncMock(return_value=42)
    monkeypatch.setattr(terminal_auth, "_finish", finish_mock)

    res = await terminal_auth.terminal_login(cfg, username="2024001", password="secret-pw", interactive=False)
    assert res["authenticated"] is True
    assert not any("https-id-scu-edu-cn-443" in u for u in fake.get_calls + fake.post_calls)
    sp_calls = [u for u in fake.get_calls if "sp_logged" in u]
    assert sp_calls and "sp_code=abc%2Bdef%2Fghi%3D" in sp_calls[0]
    assert cfg.idaas_token_path.is_file()
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.args[4] == "ST-99"


async def test_http_sso_renew_uses_persisted_idaas_token_when_cookies_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scu_litget.session_store import save_idaas_token

    cfg = _cfg(tmp_path)
    save_idaas_token(cfg, "persisted-access-token")
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    vpn_cas_entry = f"https://https-id-scu-edu-cn-443.webvpn.scu.edu.cn/cas/login?service={callback}"
    direct_cas_entry = f"https://id.scu.edu.cn/cas/login?service={callback}"

    fake = _FakeClient(
        get_routes=[
            (
                direct_cas_entry,
                [
                    _FakeResponse("https://id.scu.edu.cn/login", text="need login"),
                    _FakeResponse(
                        direct_cas_entry,
                        status_code=302,
                        headers={"Location": f"{callback}?ticket=ST-RENEWED"},
                    ),
                ],
            )
        ],
        post_routes=[
            (
                "https://id.scu.edu.cn/api/bff/v1.2/commons/session/save",
                _FakeResponse("https://id.scu.edu.cn/api/bff/v1.2/commons/session/save", payload={"success": True}),
            )
        ],
    )
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, vpn_cas_entry)))
    finish_mock = AsyncMock(return_value=65)
    monkeypatch.setattr(terminal_auth, "_finish", finish_mock)

    assert await terminal_auth.http_sso_renew(cfg) is True
    assert any("session/save" in u for u in fake.post_calls)
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.args[4] == "ST-RENEWED"


def test_describe_landing_redacts_secrets() -> None:
    resp = _FakeResponse(
        "https://id.scu.edu.cn/frontend/login#/second/auth"
        "?twoFactoryTarget=APPLICATION_TWO_FACTORY&access_token=SUPERSECRET&sp_code=SECRETSPCODE"
    )
    desc, is_2fa = terminal_auth._describe_landing(resp)  # type: ignore[arg-type]
    assert is_2fa is True
    assert "twoFactoryTarget=APPLICATION_TWO_FACTORY" in desc
    assert "SUPERSECRET" not in desc
    assert "SECRETSPCODE" not in desc


async def test_terminal_login_noninteractive_2fa_fails_without_sending_sms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": False}})
    gets.extend(
        [
            (
                f"{origin}/api/bff/v1.2/commons/user_setting_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_setting_info", payload={"data": {"user2factor": True}}),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/user_password_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_password_info", payload={"data": {}}),
            ),
        ]
    )
    posts: list[tuple[str, _FakeResponse | list[_FakeResponse]]] = [
        _sm2_key_route(),
        (
            f"{origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/rest_token",
                payload={"success": True, "data": {"access_token": "access-token"}},
            ),
        ),
        (
            f"{origin}/api/bff/v1.2/commons/session/save",
            _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"code": "400", "success": False}),
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, login_url)))

    with pytest.raises(TerminalLoginError) as exc:
        await terminal_auth.terminal_login(cfg, username="2024001", password="secret-pw", interactive=False)

    assert exc.value.reason == "two_factor_required"
    assert not any("2factor/select" in u for u in fake.get_calls)
    assert not any("send_sms" in u for u in fake.post_calls)


async def test_terminal_login_completes_sms_2fa_with_resend_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": False}})
    gets.extend(
        [
            (
                f"{origin}/api/bff/v1.2/commons/user_setting_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_setting_info", payload={"data": {"user2factor": True}}),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/user_password_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_password_info", payload={"data": {}}),
            ),
            (
                f"{origin}/api/bff/v1.2/2factor/select",
                _FakeResponse(
                    f"{origin}/api/bff/v1.2/2factor/select",
                    payload={
                        "code": "200",
                        "data": {
                            "isApp2Factor": False,
                            "bindPhoneNumber": True,
                            "formDto": {"otpCode": None, "enterpriseId": "scdx", "bindOffineDevices": False},
                        },
                    },
                ),
            ),
            (
                f"{origin}/api/bff/v1.2/2factor/sms/idv/user_info",
                _FakeResponse(
                    f"{origin}/api/bff/v1.2/2factor/sms/idv/user_info",
                    payload={"code": "200", "data": {"phoneNumber": "13800138000"}},
                ),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/sp_logged",
                _FakeResponse(f"{callback}?ticket=ST-SMS-OK"),
            ),
        ]
    )
    posts: list[tuple[str, _FakeResponse | list[_FakeResponse]]] = [
        _sm2_key_route(),
        (
            f"{origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/rest_token",
                payload={"success": True, "data": {"access_token": "access-token"}},
            ),
        ),
        (
            f"{origin}/api/bff/v1.2/commons/session/save",
            [
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"code": "400", "success": False}),
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"code": "200", "success": True}),
            ],
        ),
        (
            f"{origin}/api/bff/v1.2/2factor/send_sms",
            _FakeResponse(f"{origin}/api/bff/v1.2/2factor/send_sms", payload={"code": "200", "data": {"bindPhoneNumber": True}}),
        ),
        (
            f"{origin}/api/bff/v1.2/2factor/otpcode",
            [
                _FakeResponse(
                    f"{origin}/api/bff/v1.2/2factor/otpcode",
                    payload={"code": "400", "success": False, "message": "验证码错误"},
                ),
                _FakeResponse(f"{origin}/api/bff/v1.2/2factor/otpcode", payload={"code": "200", "success": True}),
            ],
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, login_url)))
    finish_mock = AsyncMock(return_value=68)
    monkeypatch.setattr(terminal_auth, "_finish", finish_mock)
    monkeypatch.setattr(sys, "stdin", io.StringIO("r\n000000\n654321\n"))

    res = await terminal_auth.terminal_login(
        cfg, username="2024001", password="secret-pw", interactive=True, offer_save=False
    )

    assert res["authenticated"] is True
    assert res["two_factor"] is True
    assert "654321" not in json.dumps(res)
    err_out = capsys.readouterr().err
    assert "138****8000" in err_out
    assert "13800138000" not in err_out
    assert sum(1 for u in fake.post_calls if "send_sms" in u) == 2
    otp_bodies = [b for b in fake.post_bodies if "otpCode" in b]
    assert [b["otpCode"] for b in otp_bodies] == ["000000", "654321"]
    assert sum(1 for u in fake.post_calls if "session/save" in u) == 2
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.args[4] == "ST-SMS-OK"


async def test_terminal_login_completes_mobile_push_confirm_2fa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    origin = "https://id.scu.edu.cn"
    callback = "https://webvpn.scu.edu.cn/callback/cas/ext"
    login_url, gets, _ = _login_routes({"data": {"showCaptcha": False}})
    gets.extend(
        [
            (
                f"{origin}/api/bff/v1.2/commons/user_setting_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_setting_info", payload={"data": {"user2factor": True}}),
            ),
            (
                f"{origin}/api/bff/v1.2/commons/user_password_info",
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/user_password_info", payload={"data": {}}),
            ),
            (
                f"{origin}/api/bff/v1.2/2factor/select",
                _FakeResponse(
                    f"{origin}/api/bff/v1.2/2factor/select",
                    payload={
                        "code": "200",
                        "data": {
                            "isApp2Factor": True,
                            "hasCurrentDevice": True,
                            "verifyCode": "VC-9",
                            "formDto": {"enterpriseId": "scdx", "bindOffineDevices": False},
                        },
                    },
                ),
            ),
            (
                f"{origin}/api/bff/v1.2/2factor/verify/confirm",
                [
                    _FakeResponse(f"{origin}/api/bff/v1.2/2factor/verify/confirm", payload={"code": "200", "data": {"result": "WAIT"}}),
                    _FakeResponse(f"{origin}/api/bff/v1.2/2factor/verify/confirm", payload={"code": "200", "data": {"result": "ALLOW"}}),
                ],
            ),
            (
                f"{origin}/api/bff/v1.2/commons/sp_logged",
                _FakeResponse(f"{callback}?ticket=ST-PUSH-OK"),
            ),
        ]
    )
    posts: list[tuple[str, _FakeResponse | list[_FakeResponse]]] = [
        _sm2_key_route(),
        (
            f"{origin}/api/public/bff/v1.2/rest_token",
            _FakeResponse(
                f"{origin}/api/public/bff/v1.2/rest_token",
                payload={"success": True, "data": {"access_token": "access-token"}},
            ),
        ),
        (
            f"{origin}/api/bff/v1.2/commons/session/save",
            [
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"success": False}),
                _FakeResponse(f"{origin}/api/bff/v1.2/commons/session/save", payload={"success": True}),
            ],
        ),
    ]
    fake = _FakeClient(get_routes=gets, post_routes=posts)
    monkeypatch.setattr(terminal_auth, "session_client", lambda *a, **k: fake)
    monkeypatch.setattr(terminal_auth, "_start_cas", AsyncMock(return_value=("ext", callback, login_url)))
    monkeypatch.setattr(terminal_auth, "_finish", AsyncMock(return_value=68))
    monkeypatch.setattr(sys, "stdin", io.StringIO("c\nc\n"))

    res = await terminal_auth.terminal_login(
        cfg, username="2024001", password="secret-pw", interactive=True, offer_save=False
    )

    assert res["authenticated"] is True
    assert res["two_factor"] is True
    assert sum(1 for u in fake.get_calls if "verify/confirm" in u) == 2


