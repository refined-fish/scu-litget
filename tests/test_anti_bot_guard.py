"""Unit tests verifying compliant anti-bot and CAPTCHA detection without bypassing."""

from __future__ import annotations

from scu_litget.gates import classify_gate_signals


def test_detects_cloudflare_turnstile_gate() -> None:
    res = classify_gate_signals(
        url="https://www.sciencedirect.com/science/article/pii/S0140673623012345",
        title="Just a moment...",
        html_text="<html><body><div class='cf-turnstile'></div></body></html>",
    )
    assert res is not None
    assert res["kind"] == "human_verification_required"
    assert res["reason"] == "cloudflare_challenge"


def test_detects_captcha_gate() -> None:
    res = classify_gate_signals(
        url="https://example-publisher.org/article",
        title="Security Check",
        html_text="<div class='g-recaptcha'></div><p>Verify you are human</p>",
    )
    assert res is not None
    assert res["kind"] == "human_verification_required"
    assert res["reason"] == "captcha_challenge"


def test_detects_scu_webvpn_and_idaas_login_redirects() -> None:
    res_vpn = classify_gate_signals(
        url="https://webvpn.scu.edu.cn/auth/login?returnUrl=...",
        title="WebVPN",
        html_text="<html></html>",
    )
    assert res_vpn is not None
    assert res_vpn["kind"] == "scu_auth_required"

    res_id = classify_gate_signals(
        url="https://id.scu.edu.cn/login",
        title="四川大学统一身份认证",
        html_text="<html></html>",
    )
    assert res_id is not None
    assert res_id["kind"] == "scu_auth_required"


def test_detects_sciencedirect_headless_block_page() -> None:
    huge_inline_style = "<style>" + ("A" * 80000) + "</style>"
    res = classify_gate_signals(
        url="https://https-www-sciencedirect-com-443.webvpn.scu.edu.cn/science/article/pii/S0003996925000184",
        title="ScienceDirect",
        html_text=(
            f"<html><head>{huge_inline_style}</head>"
            "<body><h1>There was a problem providing the content you requested</h1>"
            "<p>::CLOUDFLARE_ERROR_1000S_BOX::</p></body></html>"
        ),
    )
    assert res is not None
    assert res["kind"] == "human_verification_required"
    assert res["reason"] == "cloudflare_waf_block"


def test_detects_chinese_cloudflare_turnstile_title() -> None:
    res = classify_gate_signals(
        url="https://www.sciencedirect.com/science/article/pii/S0092867420304062",
        title="请稍候…",
        html_text="<html><body></body></html>",
    )
    assert res is not None
    assert res["kind"] == "human_verification_required"
    assert res["reason"] == "cloudflare_challenge"


def test_allows_normal_article_page() -> None:
    res = classify_gate_signals(
        url="https://https-www-sciencedirect-com-443.webvpn.scu.edu.cn/science/article/pii/S0140673623012345",
        title="Resolvin D1 alleviates periodontitis - ScienceDirect",
        html_text="<html><body><article><h1>Resolvin D1</h1><p>Full text content.</p></article></body></html>",
    )
    assert res is None
