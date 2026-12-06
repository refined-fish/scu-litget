"""SCU-only asset probing tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scu_litget import assets
from scu_litget.config import AppConfig
from scu_litget.models import AccessPlan, PaperMetadata


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        default_output_dir=tmp_path / "downloads",
        http_timeout=10.0,
        browser_timeout=15.0,
        login_timeout=30.0,
    )


async def test_probe_assets_extracts_figures_and_supplements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    meta = PaperMetadata(title="Test", doi="10.1016/j.test.2024.01.001", pii="S0000000000000001")
    plan = AccessPlan(recommended_tier="scu_webvpn", scu_channel="webvpn")
    html = """
    <html><body><article>
      <figure><img src="https://example.org/gr1.jpg" alt="Fig"><figcaption>Figure 1. Result.</figcaption></figure>
      <a href="https://example.org/mmc1.pdf">Supplementary Information</a>
    </article></body></html>
    """
    monkeypatch.setattr(assets, "fetch_institutional_html", AsyncMock(return_value=("https://example.org/a", html)))

    async def _run(fn: object, config: AppConfig, **kwargs: object) -> object:
        return await fn()  # type: ignore[operator]

    monkeypatch.setattr(assets, "run_with_scu_auth_retry", _run)
    result = await assets.probe_assets(meta, plan, cfg)
    kinds = {a.kind for a in result}
    assert "figure" in kinds
    assert "supplement" in kinds
    assert all(a.source.startswith("scu_") for a in result)


def test_extract_dom_assets_upgrades_sciencedirect_thumbnail() -> None:
    html = "<figure><img src='https://ars.els-cdn.com/content/image/1-s2.0-S0000000000000001-gr1_sml.jpg'><figcaption>Figure 1</figcaption></figure>"
    items = assets._extract_dom_assets("https://www.sciencedirect.com/a", html, "scu_webvpn_html")
    assert items and items[0].url.endswith("-gr1_lrg.jpg")


async def test_probe_and_download_assets_uses_single_browser_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from scu_litget import browser_auth

    cfg = _cfg(tmp_path)
    meta = PaperMetadata(
        title="Test",
        doi="10.1038/nature14539",
        landing_url="https://www.nature.com/articles/nature14539",
    )
    plan = AccessPlan(recommended_tier="scu_webvpn", scu_channel="webvpn")
    html = """
    <html><body><article>
      <figure><img src="https://media.springernature.com/lw685/fig1.jpg"><figcaption>Figure 1. First</figcaption></figure>
      <figure><img src="https://media.springernature.com/lw685/fig2.jpg"><figcaption>Figure 2. Second</figcaption></figure>
    </article></body></html>
    """
    session_opens = 0

    async def _get(url: str, **kwargs: object) -> object:
        return SimpleNamespace(
            status=200,
            url=url,
            headers={"content-type": "image/jpeg"},
            body=AsyncMock(return_value=b"\xff\xd8\xff" + b"x" * 600),
        )

    @asynccontextmanager
    async def _fake_open_ctx(config: AppConfig, *, headed: bool = False):
        nonlocal session_opens
        session_opens += 1
        page = SimpleNamespace(
            url="https://https-link-springer-com-443.webvpn.scu.edu.cn/article/10.1038/nature14539",
            goto=AsyncMock(return_value=SimpleNamespace(status=200)),
            wait_for_timeout=AsyncMock(),
            title=AsyncMock(return_value="Deep learning"),
            content=AsyncMock(return_value=html),
        )
        ctx = SimpleNamespace(request=SimpleNamespace(get=_get))
        yield ctx, page

    async def _run(fn: object, config: AppConfig, **kwargs: object) -> object:
        return await fn()  # type: ignore[operator]

    monkeypatch.setattr(browser_auth, "open_browser_context", _fake_open_ctx)
    monkeypatch.setattr(assets, "run_with_scu_auth_retry", _run)

    out_dir = tmp_path / "assets_out"
    res = await assets.probe_and_download_assets(
        out_dir,
        meta,
        plan,
        cfg,
        types=["figures"],
        names=["Figure 1"],
    )
    assert session_opens == 1
    assert res["probed_total"] == 2
    assert res["requested_count"] == 1
    assert len(res["downloaded"]) == 1
    assert Path(res["downloaded"][0]["local_path"]).is_file()
