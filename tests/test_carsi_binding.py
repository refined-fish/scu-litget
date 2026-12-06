"""Unit tests for targeted SCU CARSI (Shibboleth WAYFless) binding and UA alignment."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scu_litget.carsi import (
    bind_carsi_session,
    build_carsi_wayfless_url,
    clear_carsi_domain_bound,
    is_carsi_domain_bound,
    mark_carsi_domain_bound,
)
from scu_litget.config import DEFAULT_UA, SCU_CARSI_ENTITY_ID, AppConfig
from scu_litget.errors import ScuAuthRequiredError
from scu_litget.gates import classify_gate_signals
from scu_litget.institutional import navigate_institutional_target
from scu_litget.models import AccessPlan, PaperMetadata


def _cfg(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "downloads",
        http_timeout=10.0,
        browser_timeout=15.0,
        login_timeout=30.0,
    )
    cfg.ensure_data_dir()
    cfg.storage_state_path.write_text('{"cookies": []}', encoding="utf-8")
    return cfg


def test_default_ua_matches_cloakbrowser_chromium_146_without_edge_token() -> None:
    assert "Chrome/146.0.0.0 Safari/537.36" in DEFAULT_UA
    assert "Edg/" not in DEFAULT_UA


def test_build_carsi_wayfless_url_supports_major_top_publishers() -> None:
    sci = build_carsi_wayfless_url("https://www.science.org/doi/10.1126/science.abj8754")
    assert sci == (
        "https://www.science.org/action/ssostart"
        "?idp=https%3A%2F%2Fidp.scu.edu.cn%2Fidp%2Fshibboleth"
        "&redirectUri=%2Fdoi%2F10.1126%2Fscience.abj8754"
    )

    sci_adv = build_carsi_wayfless_url("https://advances.science.org/doi/10.1126/sciadv.123456")
    assert sci_adv is not None and sci_adv.startswith("https://advances.science.org/action/ssostart?")

    pnas = build_carsi_wayfless_url("https://www.pnas.org/doi/10.1073/pnas.2024000121")
    assert pnas is not None and "www.pnas.org/action/ssostart" in pnas

    nejm = build_carsi_wayfless_url("https://www.nejm.org/doi/full/10.1056/NEJMoa2400001")
    assert nejm is not None and "www.nejm.org/action/ssostart" in nejm

    lancet = build_carsi_wayfless_url("https://www.thelancet.com/journals/lancet/article/PIIS0140-6736(24)00001-1/fulltext")
    assert lancet is not None and "www.thelancet.com/action/ssostart" in lancet

    nat = build_carsi_wayfless_url("https://www.nature.com/articles/nature14539")
    assert nat is not None and nat.startswith("https://sp.springer.com/saml/login?idp=")

    ieee = build_carsi_wayfless_url("https://ieeexplore.ieee.org/document/9356353")
    assert ieee is not None and ieee.startswith("https://ieeexplore.ieee.org/servlet/wayf.jsp?entityId=")

    sd = build_carsi_wayfless_url("https://www.sciencedirect.com/science/article/pii/S0092867420304062")
    assert sd is not None and sd.startswith("https://auth.elsevier.com/ShibAuth/institutionLogin?entityID=")

    oup = build_carsi_wayfless_url("https://academic.oup.com/nar/article/52/D1/D1/123456")
    assert oup is not None and oup.startswith("https://academic.oup.com/Shibboleth.sso/Login?entityID=")

    assert SCU_CARSI_ENTITY_ID == "https://idp.scu.edu.cn/idp/shibboleth"
    assert build_carsi_wayfless_url("https://unknown-publisher.example.org/paper/1") is None


def test_gate_detector_flags_scu_idaas_827_browser_mismatch() -> None:
    res = classify_gate_signals(
        url="https://id.scu.edu.cn/enduser/api/application/plugin_carsi/scdxplugin_carsi/login?service=...",
        title="",
        html_text='{"code":"827","errors":["Invalid token ,browser mismatch"], "success":false}',
    )
    assert res is not None
    assert res["kind"] == "scu_auth_required"


async def test_bind_carsi_session_accepts_shibboleth_consent_and_marks_bound(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    target = "https://www.science.org/doi/10.1126/science.abj8754"
    wayfless = build_carsi_wayfless_url(target)
    assert wayfless is not None

    consent_clicked = False

    class _FakeLocator:
        def __init__(self, selector: str) -> None:
            self.selector = selector

        @property
        def first(self) -> "_FakeLocator":
            return self

        async def count(self) -> int:
            if "j_username" in self.selector:
                return 0
            if "_eventId_proceed" in self.selector and not consent_clicked:
                return 1
            return 0

        async def is_visible(self) -> bool:
            return True

        async def click(self) -> None:
            nonlocal consent_clicked
            consent_clicked = True
            page.url = target

    class _FakePage:
        def __init__(self) -> None:
            self.url = ""
            self.gotos: list[str] = []

        async def goto(self, url: str, **kwargs: object) -> object:
            self.gotos.append(url)
            if "ssostart" in url:
                self.url = "https://idp.scu.edu.cn/idp/profile/SAML2/Redirect/SSO?execution=e1s2"
            else:
                self.url = url
            return SimpleNamespace(status=200)

        async def wait_for_timeout(self, ms: int) -> None:
            return None

        async def title(self) -> str:
            return "Science Article"

        async def content(self) -> str:
            return "<html><body>Article</body></html>"

        def locator(self, selector: str) -> _FakeLocator:
            return _FakeLocator(selector)

    page = _FakePage()
    status = await bind_carsi_session(page, wayfless, target, cfg, headed=False)
    assert status == 200
    assert consent_clicked is True
    assert page.url == target
    assert is_carsi_domain_bound(cfg, "www.science.org") is True

    # Subsequent navigation reuses pre-bound state directly without hitting ssostart again.
    meta = PaperMetadata(doi="10.1126/science.abj8754", landing_url=target, publisher_domain="www.science.org")
    plan = AccessPlan(
        recommended_tier="scu_carsi",
        scu_channel="carsi",
        webvpn_supported=False,
        carsi_target_url=target,
        carsi_sso_url=wayfless,
    )
    page.gotos.clear()
    _, _, used_prebound = await navigate_institutional_target(page, meta, plan, cfg, headed=False)
    assert used_prebound is True
    assert page.gotos == [target]

    # Forced re-bind clears stale assumption and hits WAYFless again.
    clear_carsi_domain_bound(cfg, "www.science.org")
    assert is_carsi_domain_bound(cfg, "www.science.org") is False


async def test_bind_carsi_session_surfaces_scu_auth_required_when_stalled_on_id_scu(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    target = "https://ieeexplore.ieee.org/document/9356353"
    wayfless = build_carsi_wayfless_url(target)
    assert wayfless is not None

    page = SimpleNamespace(
        url="https://id.scu.edu.cn/enduser/api/application/plugin_carsi/scdxplugin_carsi/login?service=...",
        goto=AsyncMock(return_value=SimpleNamespace(status=401)),
        wait_for_timeout=AsyncMock(),
        title=AsyncMock(return_value=""),
        content=AsyncMock(return_value='{"code":"827","message":"Invalid token ,browser mismatch"}'),
    )
    with pytest.raises(ScuAuthRequiredError):
        await bind_carsi_session(page, wayfless, target, cfg, headed=False)
