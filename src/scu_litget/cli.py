"""Unified CLI entrypoint (`scu-litget`) for SCU institutional literature retrieval."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .auth import (
    auth_hint,
    auth_login,
    auth_logout,
    auth_save_credentials,
    auth_status,
    ensure_scu_session,
    run_with_scu_auth_retry,
)
from .carsi import build_carsi_wayfless_url, mark_carsi_domain_bound
from .config import CARSI_DS_URL, AppConfig, ConfigError
from .environment import (
    cloakbrowser_install_command,
    has_gui,
    install_hints,
)
from .errors import (
    BrowserBusyError,
    BrowserUnavailableError,
    FetchFailedError,
    HumanVerificationRequiredError,
    ScuAuthRequiredError,
)
from .identifiers import canonical_slug, parse_identifier
from .metadata import resolve_paper
from .models import PaperMetadata, ParsedIdentifier, make_error, make_ok
from .onboarding import (
    ensure_onboarding,
    mark_completed,
    mark_skipped,
    onboarding_status,
    reset_onboarding,
    run_onboarding,
)
from .setup_env import (
    ensure_managed_skill_up_to_date,
    install_global_skill,
    run_doctor,
    self_update_cli,
    setup_cloakbrowser,
    uninstall_global_skill,
    uninstall_uv_tool_env,
)
from .webvpn import to_webvpn_url


def _print_json(payload: dict[str, Any], *, compact: bool = False) -> None:
    if compact:
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _split_csv(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts or None


async def _preflight_scu_auth(args: argparse.Namespace, config: AppConfig) -> None:
    """Validate identifier and ensure an SCU session exists before retrieval."""
    try:
        parse_identifier(args.identifier)
    except ValueError:
        return  # let command handler surface the structured `input` error
    await ensure_scu_session(
        config,
        headed=bool(getattr(args, "headed", False)),
        auto_login=not bool(getattr(args, "no_auto_login", False)),
    )


def _read_password(args: argparse.Namespace, *, prompt: str = "密码: ") -> str:
    """Read a password from stdin (never from argv) for non-interactive credential provisioning."""
    if getattr(args, "password_stdin", False):
        if sys.stdin is None:
            raise ValueError("标准输入不可用，无法读取 --password-stdin。")
        line = sys.stdin.readline()
        if not line:
            raise ValueError("--password-stdin 未从标准输入读取到密码。")
        password = line.rstrip("\r\n")
        if not password:
            raise ValueError("密码不能为空。")
        return password
    if sys.stdin is not None and sys.stdin.isatty():
        password = getpass.getpass(prompt, stream=sys.stderr)
        if not password:
            raise ValueError("密码不能为空。")
        return password
    raise ValueError("非交互式终端必须使用 --password-stdin 从标准输入提供密码。")


async def _cmd_info(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    return make_ok(
        {
            "parsed": parsed.to_dict(),
            "metadata": meta.to_dict(),
            "access_plan": plan.to_dict(),
        }
    ), 0


def _resolve_pdf_path(out_dir: Path, parsed: ParsedIdentifier, meta: PaperMetadata) -> Path:
    """Prefer the canonical DOI/PII/PMCID/PMID filename, falling back to an existing raw-slug file."""
    canon = out_dir / f"{canonical_slug(parsed, meta)}.pdf"
    if canon.is_file():
        return canon
    legacy = out_dir / f"{parsed.slug}.pdf"
    if legacy != canon and legacy.is_file():
        return legacy
    return canon


async def _cmd_pdf(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .institutional import fetch_institutional_pdf
    from .pdf import validate_pdf_file

    config = AppConfig.load(args.output)
    parse_identifier(args.identifier)
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    out_dir = Path(args.output).expanduser() if args.output else config.default_output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = _resolve_pdf_path(out_dir, parsed, meta)

    if pdf_path.is_file():
        ok, pages, _ = validate_pdf_file(pdf_path)
        if ok:
            return make_ok(
                {
                    "pdf_path": str(pdf_path.resolve()),
                    "page_count": pages,
                    "size_bytes": pdf_path.stat().st_size,
                    "source": "local_cache",
                    "tier": "cache",
                    "metadata": meta.to_dict(),
                }
            ), 0

    await _preflight_scu_auth(args, config)
    inst_res = await run_with_scu_auth_retry(
        lambda: fetch_institutional_pdf(meta, plan, pdf_path, config, headed=args.headed),
        config,
        headed=args.headed,
        auto_login=not args.no_auto_login,
    )
    inst_res["tier"] = f"scu_{plan.scu_channel}"
    inst_res["access_plan"] = plan.to_dict()
    inst_res["metadata"] = meta.to_dict()
    return make_ok(inst_res), 0


async def _cmd_text(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .institutional import fetch_institutional_text, load_cached_markdown_view

    config = AppConfig.load(args.output)
    parse_identifier(args.identifier)
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    out_dir = Path(args.output).expanduser() if args.output else config.default_output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = canonical_slug(parsed, meta)
    md_path = out_dir / f"{slug}.md"
    pdf_path = _resolve_pdf_path(out_dir, parsed, meta)
    sections = _split_csv(args.sections)

    cached_view = load_cached_markdown_view(
        md_path,
        pdf_path,
        fallback_title=meta.title,
        outline=args.outline,
        sections_filter=sections,
        max_chars=args.max_chars,
    )
    if cached_view is not None:
        md_out, render_meta = cached_view
        return make_ok(
            {
                "tier": "cache",
                "source": render_meta.get("source"),
                "markdown_path": str(md_path.resolve()),
                "pdf_path": render_meta.get("pdf_path") or (str(pdf_path.resolve()) if pdf_path.is_file() else None),
                "content": md_out,
                "render": render_meta,
                "metadata": meta.to_dict(),
            }
        ), 0

    await _preflight_scu_auth(args, config)
    md_out, render_meta = await run_with_scu_auth_retry(
        lambda: fetch_institutional_text(
            meta,
            plan,
            md_path,
            pdf_path,
            config,
            outline=args.outline,
            sections_filter=sections,
            max_chars=args.max_chars,
            headed=args.headed,
        ),
        config,
        headed=args.headed,
        auto_login=not args.no_auto_login,
    )
    return make_ok(
        {
            "tier": f"scu_{plan.scu_channel}",
            "source": render_meta.get("source"),
            "markdown_path": str(md_path.resolve()),
            "pdf_path": render_meta.get("pdf_path") or (str(pdf_path.resolve()) if pdf_path.is_file() else None),
            "content": md_out,
            "render": render_meta,
            "metadata": meta.to_dict(),
        }
    ), 0


async def _cmd_assets(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .assets import probe_and_download_assets, probe_assets

    config = AppConfig.load(args.output)
    await _preflight_scu_auth(args, config)
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    out_dir = Path(args.output).expanduser() if args.output else config.default_output_dir
    slug = canonical_slug(parsed, meta)
    assets_dir = out_dir / f"{slug}_assets"
    pdf_path = Path(args.pdf).expanduser() if args.pdf else _resolve_pdf_path(out_dir, parsed, meta)

    if not args.download:
        probed = await probe_assets(
            meta,
            plan,
            config,
            headed=args.headed,
            auto_login=not args.no_auto_login,
        )
        return make_ok(
            {
                "mode": "probe",
                "metadata": meta.to_dict(),
                "total": len(probed),
                "figures": [a.to_dict() for a in probed if a.kind == "figure"],
                "supplements": [a.to_dict() for a in probed if a.kind == "supplement"],
                "other": [a.to_dict() for a in probed if a.kind not in ("figure", "supplement")],
                "local_pdf_available": pdf_path.is_file(),
            }
        ), 0

    dl_res = await probe_and_download_assets(
        assets_dir,
        meta,
        plan,
        config,
        types=_split_csv(args.types),
        names=_split_csv(args.names),
        headed=args.headed,
        auto_login=not args.no_auto_login,
        pdf_fallback_path=pdf_path if pdf_path.is_file() else None,
    )
    dl_res["mode"] = "download"
    dl_res["metadata"] = meta.to_dict()
    return make_ok(dl_res), 0


async def _cmd_auth(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    if args.auth_action == "status":
        try_renew = bool(args.renew) and not bool(args.no_renew)
        data = await auth_status(config, try_silent_renew=try_renew)
        return make_ok(data), 0
    if args.auth_action == "save":
        username = (args.username or "").strip()
        if not username:
            return make_error(
                "input",
                "`scu-litget auth save` 需要 `--username <学工号>`。",
                hint="示例：`scu-litget auth save --username 2024xxxxxx`（随后隐藏输入密码），或管道传入：`... | scu-litget auth save --username 2024xxxxxx --password-stdin`。",
            ), 1
        data = auth_save_credentials(username, _read_password(args), config=config)
        if data.get("saved"):
            mark_completed(config, reason="auth save")
            return make_ok(data), 0
        return make_error(
            "config_write_failed",
            "账号密码未能写入配置文件。",
            hint=f"请检查配置目录权限：{config.config_dir}；服务器环境可用 SCU_LITGET_USERNAME / SCU_LITGET_PASSWORD 注入。",
            details=data,
        ), 6
    if args.auth_action == "login":
        password = _read_password(args) if args.password_stdin else None
        data = await auth_login(
            config,
            timeout_sec=args.timeout,
            username=args.username,
            password=password,
            save=args.save,
        )
        if data.get("authenticated"):
            mark_completed(config, reason="auth login")
        return make_ok(data), 0
    if args.auth_action == "logout":
        data = auth_logout(config, forget=args.forget)
        if args.forget:
            reset_onboarding(config)
        return make_ok(data), 0
    return make_error("input", f"Unknown auth action: {args.auth_action}"), 1


async def _cmd_init(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    if args.skip:
        mark_skipped(config)
        return make_ok({"status": "skipped", **onboarding_status(config)}), 0
    res = await run_onboarding(
        config,
        force=args.force,
        login_now=not args.no_login,
    )
    status = res.get("status")
    if status == "save_failed":
        return make_error(
            "config_write_failed",
            "初始化完成，但账号密码未能写入配置文件。",
            hint=f"请检查配置目录权限：{config.config_dir}；服务器环境可用 SCU_LITGET_USERNAME / SCU_LITGET_PASSWORD 注入。",
            details=res,
        ), 6
    return make_ok(res), 0


async def _cmd_setup(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    skill_res = install_global_skill(custom_skill_dir=args.skill_dir)
    browser_res = setup_cloakbrowser(config, args.browser)
    init_res = None
    if not args.no_init:
        init_res = await run_onboarding(config, login_now=not args.login)
        if init_res.get("status") == "completed":
            mark_completed(config, reason="setup")
    login_res = None
    if args.login:
        login_res = await auth_login(config)
        if login_res.get("authenticated"):
            mark_completed(config, reason="setup login")
    doctor_res = await run_doctor(config)
    code = 0
    browser_status = browser_res.get("status")
    if args.browser == "install" and browser_status not in ("installed", "available", "skipped"):
        code = 4
    if init_res and init_res.get("status") == "save_failed":
        code = 6
    return make_ok(
        {
            "skill_install": skill_res,
            "browser_setup": browser_res,
            "onboarding": init_res,
            "login": login_res,
            "doctor": doctor_res,
        }
    ), code


async def _cmd_install_skill(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    res = install_global_skill(custom_skill_dir=args.skill_dir)
    return make_ok(res), 0


async def _cmd_uninstall_skill(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    res = uninstall_global_skill(custom_skill_dir=args.skill_dir)
    return make_ok(res), 0


async def _cmd_doctor(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    res = await run_doctor(config)
    return make_ok(res), 0


def _remove_tree(path: Path, removed: list[str]) -> None:
    if path.is_dir():
        import shutil

        shutil.rmtree(path, ignore_errors=True)
        removed.append(str(path))


def _is_legacy_owned_dir(path: Path) -> bool:
    if not path.is_dir() or path.name != "scu-lit":
        return False
    return any(
        (path / name).is_file()
        for name in ("config.json", "storage_state.json", "installation.json", "onboarding.json")
    )


async def _cmd_update(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Rebuild the isolated `uv tool` environment and refresh Skill + CloakBrowser kernel."""
    return self_update_cli(
        source=getattr(args, "source", None),
        local_path=getattr(args, "local", None),
        remote=bool(getattr(args, "remote", False)),
        browser=getattr(args, "browser", "install"),
        no_init=bool(getattr(args, "no_init", False)),
        login=bool(getattr(args, "login", False)),
    )


async def _cmd_uninstall(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Remove this tool's managed Skill, private CloakBrowser cache, config/session data, and `uv tool` env."""
    config = AppConfig.load()
    skill_res = uninstall_global_skill()
    removed: list[str] = []
    _remove_tree(config.browser_cache_dir, removed)
    if config.installation_path.is_file():
        try:
            config.installation_path.unlink(missing_ok=True)
            removed.append(str(config.installation_path))
        except OSError:
            pass

    keep_config = bool(getattr(args, "keep_config", False)) and not bool(getattr(args, "purge", False))
    if not keep_config:
        _remove_tree(config.browser_profile_dir, removed)
        for path in (
            config.storage_state_path,
            config.idaas_token_path,
            config.site_list_cache_path,
            config.acl_cache_path,
            config.carsi_state_path,
            config.session_check_path,
            config.device_id_path,
            config.onboarding_path,
            config.config_path,
        ):
            if path.is_file():
                try:
                    path.unlink(missing_ok=True)
                    removed.append(str(path))
                except OSError:
                    pass
        _remove_tree(config.data_dir, removed)
        _remove_tree(config.config_dir, removed)
        if config.data_dir.name == "scu-litget":
            legacy_data = config.data_dir.parent / "scu-lit"
            if _is_legacy_owned_dir(legacy_data):
                _remove_tree(legacy_data, removed)
        if config.config_dir.name == "scu-litget":
            legacy_cfg = config.config_dir.parent / "scu-lit"
            if _is_legacy_owned_dir(legacy_cfg):
                _remove_tree(legacy_cfg, removed)

    keep_env = bool(getattr(args, "keep_env", False))
    uv_res: dict[str, Any] = (
        {"status": "kept", "removed_packages": []}
        if keep_env
        else uninstall_uv_tool_env()
    )
    if uv_res.get("status") == "failed":
        return (
            make_error(
                "uninstall_failed",
                "已清理本地受管 Skill、私有浏览器内核及配置缓存，但移除 uv tool 环境失败。",
                details={
                    "skill": skill_res,
                    "removed": removed,
                    "purged": not keep_config,
                    "uv_tool": uv_res,
                },
            ),
            5,
        )

    return make_ok(
        {
            "skill": skill_res,
            "removed": removed,
            "purged": not keep_config,
            "uv_tool": uv_res,
        }
    ), 0


async def _cmd_open(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    if not has_gui():
        return make_error(
            "gui_unavailable",
            "`scu-litget open` 需要桌面图形环境来显示浏览器窗口（当前未检测到，例如 SSH/无桌面服务器）。",
            hint="请在有桌面的电脑上运行该命令；若检测有误可设置环境变量 SCU_LITGET_GUI=1。",
        ), 4
    _, meta, plan = await resolve_paper(args.identifier, config)
    if args.carsi:
        raw_target = meta.landing_url or (f"https://doi.org/{meta.doi}" if meta.doi else CARSI_DS_URL)
        target = plan.carsi_sso_url or build_carsi_wayfless_url(raw_target) or raw_target
        channel_used = "carsi"
    elif args.webvpn:
        raw_target = (
            f"https://www.sciencedirect.com/science/article/pii/{meta.pii}"
            if meta.pii
            else (meta.landing_url or f"https://doi.org/{meta.doi}")
        )
        target = to_webvpn_url(raw_target)
        channel_used = "webvpn"
    else:
        from .institutional import build_institutional_target_url

        raw_target = build_institutional_target_url(meta, plan)
        target = (
            (plan.carsi_sso_url or build_carsi_wayfless_url(raw_target) or raw_target)
            if plan.scu_channel == "carsi"
            else raw_target
        )
        channel_used = plan.scu_channel

    from .browser_auth import open_browser_context

    async with open_browser_context(config, headed=True) as (context, page):
        await page.goto(target, wait_until="domcontentloaded", timeout=int(config.browser_timeout * 1000))
        while context.pages:
            await asyncio.sleep(0.5)

    if channel_used == "carsi" and meta.publisher_domain:
        mark_carsi_domain_bound(config, meta.publisher_domain)

    return make_ok(
        {
            "opened_url": target,
            "channel": channel_used,
            "storage_state_updated": config.storage_state_path.is_file(),
        }
    ), 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scu-litget",
        description="Sichuan University (SCU) institutional literature retrieval CLI (WebVPN/CARSI).",
    )
    parser.add_argument("--version", action="version", version=f"scu-litget {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # info
    p_info = sub.add_parser("info", help="Resolve publisher metadata and SCU routing plan")
    p_info.add_argument("identifier", help="DOI, PMID, PMCID, PII, or publisher URL")
    p_info.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # text
    p_text = sub.add_parser("text", help="Fetch structured Markdown full text through SCU channel")
    p_text.add_argument("identifier", help="DOI, PMID, PMCID, PII, or publisher URL")
    p_text.add_argument("-o", "--output", help="Output directory (default: ./downloads)")
    p_text.add_argument("--outline", action="store_true", help="Return section headings and lengths only")
    p_text.add_argument("--sections", help="Comma-separated section title substrings (e.g. Methods,Results)")
    p_text.add_argument("--max-chars", type=int, help="Maximum returned characters")
    p_text.add_argument("--headed", action="store_true", help="Use visible browser window for manual gates")
    p_text.add_argument("--no-auto-login", action="store_true", help="Do not log in automatically (only lossless SSO renewal)")
    p_text.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # pdf
    p_pdf = sub.add_parser("pdf", help="Download and validate a PDF through the SCU channel")
    p_pdf.add_argument("identifier", help="DOI, PMID, PMCID, PII, or publisher URL")
    p_pdf.add_argument("-o", "--output", help="Output directory (default: ./downloads)")
    p_pdf.add_argument("--headed", action="store_true", help="Use visible browser window for manual gates")
    p_pdf.add_argument("--no-auto-login", action="store_true", help="Do not log in automatically (only lossless SSO renewal)")
    p_pdf.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # assets
    p_assets = sub.add_parser("assets", help="Probe or download high-res figures and supplementary materials")
    p_assets.add_argument("identifier", help="DOI, PMID, PMCID, PII, or publisher URL")
    mode_grp = p_assets.add_mutually_exclusive_group()
    mode_grp.add_argument("--probe", action="store_true", help="Probe available figures & supplements (default)")
    mode_grp.add_argument("--download", action="store_true", help="Download matching figures/supplements")
    p_assets.add_argument("--types", help="Comma-separated asset types: figures,supplements")
    p_assets.add_argument("--names", help="Comma-separated filename/label filters")
    p_assets.add_argument("-o", "--output", help="Output directory (default: ./downloads)")
    p_assets.add_argument("--pdf", help="Local PDF path for embedded image fallback extraction")
    p_assets.add_argument("--headed", action="store_true", help="Use visible browser window")
    p_assets.add_argument("--no-auto-login", action="store_true", help="Do not log in automatically (only lossless SSO renewal)")
    p_assets.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # auth
    p_auth = sub.add_parser("auth", help="Manage the persistent SCU institutional session and saved credentials")
    p_auth.add_argument("auth_action", choices=("login", "status", "logout", "save"), help="Auth operation")
    p_auth.add_argument("--username", help="Username for login/save (password is prompted or read from stdin)")
    p_auth.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from the first line of stdin instead of prompting (never pass passwords in argv)",
    )
    p_auth.add_argument(
        "--save",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="With login: save credentials on success (--save) or do not save/ask (--no-save)",
    )
    p_auth.add_argument("--forget", action="store_true", help="With logout: also delete saved SCU credentials")
    p_auth.add_argument("--timeout", type=float, help="Interactive login timeout seconds (default: 300)")
    p_auth.add_argument("--renew", action="store_true", help="Attempt lossless IdP SSO renewal during status")
    p_auth.add_argument("--no-renew", action="store_true", help=argparse.SUPPRESS)
    p_auth.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # open
    p_open = sub.add_parser("open", help="Open paper in visible persistent SCU browser for manual CARSI/checks")
    p_open.add_argument("identifier", help="DOI, PMID, PMCID, PII, or publisher URL")
    ch_grp = p_open.add_mutually_exclusive_group()
    ch_grp.add_argument("--webvpn", action="store_true", help="Open via SCU WebVPN")
    ch_grp.add_argument("--carsi", action="store_true", help="Open direct URL for CARSI / Institutional Login")
    p_open.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # init
    p_init = sub.add_parser("init", aliases=["onboard"], help="Save SCU credentials for automatic login")
    p_init.add_argument("--skip", action="store_true", help="Skip now; ask again on the next startup")
    p_init.add_argument("--force", action="store_true", help="Run onboarding even if credentials are already saved")
    p_init.add_argument("--no-login", action="store_true", help="Only save credentials; do not verify login now")
    p_init.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # setup
    p_setup = sub.add_parser("setup", help="Install global Agent skill, CloakBrowser kernel, and run diagnostics")
    p_setup.add_argument("--login", action="store_true", help="Also run SCU login after installing skill/kernel")
    p_setup.add_argument("--no-init", action="store_true", help="Skip the first-run credential onboarding")
    p_setup.add_argument(
        "--browser",
        choices=("install", "skip"),
        default="install",
        help="Install/check the CloakBrowser 0.6.5 kernel (default) or skip",
    )
    p_setup.add_argument("--skill-dir", help="Install skill into a custom directory instead of ~/.agents/skills")
    p_setup.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # install-skill
    p_install_skill = sub.add_parser("install-skill", help="Install scu-litget skill into ~/.agents/skills")
    p_install_skill.add_argument("--skill-dir", help="Custom target skill directory")
    p_install_skill.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # uninstall-skill
    p_uninstall_skill = sub.add_parser("uninstall-skill", help="Remove installed scu-litget global skill")
    p_uninstall_skill.add_argument("--skill-dir", help="Custom target skill directory to remove")
    p_uninstall_skill.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # doctor
    p_doctor = sub.add_parser("doctor", help="Check CloakBrowser kernel, config, Skill and SCU auth")
    p_doctor.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # update
    p_update = sub.add_parser(
        "update",
        aliases=["upgrade"],
        help="Cleanly rebuild the isolated uv tool environment and sync Skill & CloakBrowser kernel",
    )
    src_grp = p_update.add_mutually_exclusive_group()
    src_grp.add_argument("--source", help="Custom package/git spec passed to `uv tool install`")
    src_grp.add_argument(
        "--local",
        nargs="?",
        const="",
        default=None,
        help="Install/update in editable mode from a local repo directory (defaults to CWD)",
    )
    src_grp.add_argument(
        "--remote",
        action="store_true",
        help="Force updating from remote GitHub repository even if currently installed as editable",
    )
    p_update.add_argument(
        "--browser",
        choices=("install", "skip"),
        default="install",
        help="Verify/install the private CloakBrowser 0.6.5 kernel after updating (default: install)",
    )
    p_update.add_argument("--no-init", action="store_true", help="Skip onboarding prompt if credentials are not yet set")
    p_update.add_argument("--login", action="store_true", help="Also verify/refresh SCU login after updating")
    p_update.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # uninstall
    p_uninstall = sub.add_parser(
        "uninstall",
        help="Remove this tool's Skill, private CloakBrowser kernel, config/session data, and uv tool environment",
    )
    p_uninstall.add_argument("--keep-config", action="store_true", help="Keep config, credentials and session files")
    p_uninstall.add_argument("--keep-env", action="store_true", help="Only remove caches/Skill/config without removing the uv tool environment")
    p_uninstall.add_argument("--purge", action="store_true", help="Compatibility flag (credentials/session are removed by default)")
    p_uninstall.add_argument("--yes", action="store_true", help="Compatibility non-interactive flag")
    p_uninstall.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    level_name = (os.environ.get("SCU_LITGET_LOG_LEVEL") or os.environ.get("LITGET_LOG_LEVEL") or "").strip().upper()
    if level_name:
        level = getattr(logging, level_name, None)
        if isinstance(level, int):
            logging.basicConfig(level=level, format="[scu-litget] %(levelname)s %(message)s")

    parser = build_parser()
    args = parser.parse_args()
    compact = bool(getattr(args, "compact", False))

    handlers = {
        "info": _cmd_info,
        "text": _cmd_text,
        "pdf": _cmd_pdf,
        "assets": _cmd_assets,
        "auth": _cmd_auth,
        "init": _cmd_init,
        "onboard": _cmd_init,
        "open": _cmd_open,
        "setup": _cmd_setup,
        "install-skill": _cmd_install_skill,
        "uninstall-skill": _cmd_uninstall_skill,
        "doctor": _cmd_doctor,
        "update": _cmd_update,
        "upgrade": _cmd_update,
        "uninstall": _cmd_uninstall,
    }

    async def _dispatch() -> tuple[dict[str, Any], int]:
        if args.command not in ("uninstall", "uninstall-skill", "install-skill", "setup", "update", "upgrade"):
            ensure_managed_skill_up_to_date()
        if args.command in ("text", "pdf", "assets", "open"):
            try:
                await ensure_onboarding(AppConfig.load())
            except Exception as exc:
                print(f"[scu-litget] 初始化检查失败（继续执行原命令）：{type(exc).__name__}: {exc}", file=sys.stderr)
        return await handlers[args.command](args)

    try:
        payload, code = asyncio.run(_dispatch())
    except ConfigError as exc:
        payload, code = make_error("config", str(exc)), 6
    except ValueError as exc:
        payload, code = make_error("input", str(exc)), 1
    except ScuAuthRequiredError as exc:
        details: dict[str, Any] = {"reason": exc.reason}
        if exc.retry_after is not None:
            details["retry_after_sec"] = round(float(exc.retry_after), 1)
        payload = make_error(
            "scu_auth_required",
            str(exc),
            hint=auth_hint(AppConfig.load(), exc.reason),
            details=details,
        )
        code = 2
    except HumanVerificationRequiredError as exc:
        ident = getattr(args, "identifier", "")
        cmd = args.command if args.command in ("pdf", "text", "assets") else "pdf"
        hint = (
            f'检测到人机验证/反爬拦截，请由本人运行 `scu-litget {cmd} "{ident}" --headed` 在可见浏览器窗口中完成验证。'
            if has_gui()
            else "检测到人机验证/反爬拦截，当前无图形界面无法由本人完成验证；请在有桌面浏览器的电脑上使用 `--headed` 重试。"
        )
        payload = make_error(
            "human_verification_required",
            str(exc),
            hint=hint,
            details={
                "url": exc.url,
                "reason": exc.reason,
                "challenge_type": exc.reason,
                "browser": exc.browser,
                "http_status": exc.http_status,
            },
        )
        code = 3
    except BrowserBusyError as exc:
        payload = make_error(
            "browser_busy",
            str(exc),
            hint="请等待当前正在运行的 `scu-litget` 命令结束后再串行执行下一条命令，切勿并发调用 `pdf`/`text`/`assets`/`open`。",
            details={"reason": "profile_lock_timeout"},
        )
        code = 4
    except BrowserUnavailableError as exc:
        payload = make_error(
            "browser_unavailable",
            str(exc),
            details={
                "install_hints": install_hints(),
                "cloakbrowser_install_command": cloakbrowser_install_command(),
            },
        )
        code = 4
    except FetchFailedError as exc:
        payload = make_error(
            "service",
            str(exc),
            details={
                "url": exc.url,
                "challenge_type": exc.challenge_type,
                "browser": exc.browser,
                "http_status": exc.http_status,
            },
        )
        code = 5
    except Exception as exc:
        payload, code = make_error("service", str(exc)), 5

    _print_json(payload, compact=compact)
    sys.exit(code)


if __name__ == "__main__":
    main()
