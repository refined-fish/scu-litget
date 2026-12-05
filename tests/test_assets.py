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
