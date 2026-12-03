"""Unified CLI entrypoint (`litget`) for tiered literature retrieval."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any

from . import __version__
from .assets import download_assets, probe_assets
from .browser_auth import (
    BrowserUnavailableError,
    HumanVerificationRequiredError,
    ScuAuthRequiredError,
    auth_login,
    auth_logout,
    auth_status,
    open_browser_context,
    run_with_scu_auth_retry,
)
from .config import CARSI_DS_URL, AppConfig
from .fulltext_oa import (
    fetch_arxiv_html_markdown,
    fetch_jats_xml,
    format_jats_markdown,
    parse_jats_xml,
)
from .institutional import (
    build_institutional_target_url,
    fetch_institutional_pdf,
    fetch_institutional_text,
)
from .models import make_error, make_ok
from .pdf_oa import download_oa_pdf, extract_markdown_from_pdf, validate_pdf_file
from .resolver import resolve_paper
from .setup_env import install_global_skill, run_doctor, uninstall_global_skill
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


async def _cmd_pdf(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load(args.output)
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    out_dir = Path(args.output).expanduser() if args.output else config.default_output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = out_dir / f"{parsed.slug}.pdf"

    # Reuse valid local PDF if already cached unless user forces institutional re-download
    if pdf_path.is_file() and not args.force_institution:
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

    # Tier 1: Public OA PDF
    if not args.force_institution and meta.oa_pdf_urls:
        oa_res = await download_oa_pdf(meta.oa_pdf_urls, pdf_path, config)
        if oa_res:
            oa_res["tier"] = "tier1_public_oa"
            oa_res["metadata"] = meta.to_dict()
            return make_ok(oa_res), 0

    # Tier 2: SCU Institutional Fallback
    inst_res = await run_with_scu_auth_retry(
        lambda: fetch_institutional_pdf(meta, plan, pdf_path, config, headed=args.headed),
        config,
        headed=args.headed,
        auto_login=not args.no_auto_login,
    )
    inst_res["tier"] = f"tier2_scu_{plan.scu_channel}"
    inst_res["access_plan"] = plan.to_dict()
    inst_res["metadata"] = meta.to_dict()
    return make_ok(inst_res), 0


async def _cmd_text(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load(args.output)
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    out_dir = Path(args.output).expanduser() if args.output else config.default_output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"{parsed.slug}.md"
    pdf_path = out_dir / f"{parsed.slug}.pdf"
    sections = _split_csv(args.sections)

    # Tier 1A: PMC / Europe PMC JATS XML
    if not args.force_institution and meta.pmcid:
        try:
            xml_text, xml_src = await fetch_jats_xml(meta.pmcid, config)
            jats_parsed = parse_jats_xml(xml_text, meta.pmcid)
            md_out, render_meta = format_jats_markdown(
                jats_parsed,
                outline=args.outline,
                sections_filter=sections,
                max_chars=args.max_chars,
            )
            if not args.outline and not sections and not args.max_chars:
                md_path.write_text(md_out, encoding="utf-8")
            elif not md_path.exists():
                full_md, _ = format_jats_markdown(jats_parsed, outline=False)
                md_path.write_text(full_md, encoding="utf-8")

            return make_ok(
                {
                    "tier": "tier1_pmc_jats",
                    "source": xml_src,
                    "markdown_path": str(md_path.resolve()),
                    "content": md_out,
                    "render": render_meta,
                    "assets_count": len(jats_parsed.assets),
                    "metadata": meta.to_dict(),
                }
            ), 0
        except Exception:
            pass

    # Tier 1B: arXiv HTML
    if not args.force_institution and meta.arxiv_id:
        arxiv_res = await fetch_arxiv_html_markdown(
            meta.arxiv_id,
            config,
            outline=args.outline,
            sections_filter=sections,
            max_chars=args.max_chars,
        )
        if arxiv_res:
            md_out, render_meta = arxiv_res
            md_path.write_text(md_out, encoding="utf-8")
            return make_ok(
                {
                    "tier": "tier1_arxiv_html",
                    "source": "arxiv_html",
                    "markdown_path": str(md_path.resolve()),
                    "content": md_out,
                    "render": render_meta,
                    "metadata": meta.to_dict(),
                }
            ), 0

    # Tier 1C: Public OA PDF -> Markdown
    if not args.force_institution:
        if pdf_path.is_file() and validate_pdf_file(pdf_path)[0]:
            oa_pdf_ok = True
            pdf_src = "local_cache"
        elif meta.oa_pdf_urls:
            oa_res = await download_oa_pdf(meta.oa_pdf_urls, pdf_path, config)
            oa_pdf_ok = oa_res is not None
            pdf_src = "oa_direct"
        else:
            oa_pdf_ok = False
            pdf_src = ""

        if oa_pdf_ok:
            md_out, render_meta = extract_markdown_from_pdf(
                pdf_path,
                outline=args.outline,
                sections_filter=sections,
                max_chars=args.max_chars,
            )
            if not md_path.exists() or (not args.outline and not sections and not args.max_chars):
                md_path.write_text(md_out, encoding="utf-8")
            return make_ok(
                {
                    "tier": "tier1_oa_pdf_markdown",
                    "source": pdf_src,
                    "pdf_path": str(pdf_path.resolve()),
                    "markdown_path": str(md_path.resolve()),
                    "content": md_out,
                    "render": render_meta,
                    "metadata": meta.to_dict(),
                }
            ), 0

    # Tier 2: SCU Institutional Channel (authenticated DOM or PDF -> Markdown)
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
            "tier": f"tier2_scu_{plan.scu_channel}",
            "source": render_meta.get("source"),
            "markdown_path": str(md_path.resolve()),
            "pdf_path": render_meta.get("pdf_path") or (str(pdf_path.resolve()) if pdf_path.is_file() else None),
            "content": md_out,
            "render": render_meta,
            "metadata": meta.to_dict(),
        }
    ), 0


async def _cmd_assets(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load(args.output)
    parsed, meta, plan = await resolve_paper(args.identifier, config)
    out_dir = Path(args.output).expanduser() if args.output else config.default_output_dir
    assets_dir = out_dir / f"{parsed.slug}_assets"
    pdf_path = Path(args.pdf).expanduser() if args.pdf else (out_dir / f"{parsed.slug}.pdf")

    probed = await probe_assets(
        meta,
        plan,
        config,
        use_institution=args.force_institution,
        headed=args.headed,
        auto_login=not args.no_auto_login,
    )

    if not args.download:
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

    dl_res = await download_assets(
        probed,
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
    if args.auth_action == "login":
        data = await auth_login(config, timeout_sec=args.timeout)
        return make_ok(data), 0
    if args.auth_action == "logout":
        data = auth_logout(config)
        return make_ok(data), 0
    return make_error("input", f"Unknown auth action: {args.auth_action}"), 1


async def _cmd_setup(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    skill_res = install_global_skill(
        include_claude=args.claude,
        include_codex=args.codex,
        custom_skill_dir=args.skill_dir,
    )
    login_res = None
    if args.login:
        login_res = await auth_login(config)
    doctor_res = await run_doctor(config)
    return make_ok(
        {
            "skill_install": skill_res,
            "login": login_res,
            "doctor": doctor_res,
        }
    ), 0


async def _cmd_install_skill(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    res = install_global_skill(
        include_claude=args.claude,
        include_codex=args.codex,
        custom_skill_dir=args.skill_dir,
    )
    return make_ok(res), 0


async def _cmd_uninstall_skill(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    res = uninstall_global_skill(custom_skill_dir=args.skill_dir)
    return make_ok(res), 0


async def _cmd_doctor(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    res = await run_doctor(config)
    return make_ok(res), 0


async def _cmd_open(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = AppConfig.load()
    _, meta, plan = await resolve_paper(args.identifier, config)
    if args.carsi:
        target = meta.landing_url or (f"https://doi.org/{meta.doi}" if meta.doi else CARSI_DS_URL)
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
        target = build_institutional_target_url(meta, plan)
        channel_used = plan.scu_channel

    async with open_browser_context(config, headed=True, require_auth=False) as (context, _, page):
        await page.goto(target, wait_until="domcontentloaded", timeout=int(config.browser_timeout * 1000))
        # Wait until user closes all pages in the interactive window
        while context.pages:
            await asyncio.sleep(0.5)

    return make_ok(
        {
            "opened_url": target,
            "channel": channel_used,
            "storage_state_updated": config.storage_state_path.is_file(),
        }
    ), 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="litget",
        description="Tiered academic literature retrieval CLI (OA first, SCU WebVPN/CARSI fallback).",
    )
    parser.add_argument("--version", action="version", version=f"litget {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # info
    p_info = sub.add_parser("info", help="Resolve metadata, cross-IDs, OA status, and SCU access plan")
    p_info.add_argument("identifier", help="DOI, PMID, PMCID, arXiv ID, PII, or URL")
    p_info.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # text
    p_text = sub.add_parser("text", help="Fetch structured Markdown full text on demand")
    p_text.add_argument("identifier", help="DOI, PMID, PMCID, arXiv ID, PII, or URL")
    p_text.add_argument("-o", "--output", help="Output directory (default: ./downloads)")
    p_text.add_argument("--outline", action="store_true", help="Return section headings and lengths only")
    p_text.add_argument("--sections", help="Comma-separated section title substrings (e.g. Methods,Results)")
    p_text.add_argument("--max-chars", type=int, help="Maximum returned characters")
    p_text.add_argument("--force-institution", action="store_true", help="Skip Tier 1 OA and use SCU channel")
    p_text.add_argument("--headed", action="store_true", help="Use visible browser window for manual gates")
    p_text.add_argument("--no-auto-login", action="store_true", help="Disable auto browser popup when SCU session is invalid")
    p_text.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # pdf
    p_pdf = sub.add_parser("pdf", help="Download and validate original PDF (OA first -> SCU fallback)")
    p_pdf.add_argument("identifier", help="DOI, PMID, PMCID, arXiv ID, PII, or URL")
    p_pdf.add_argument("-o", "--output", help="Output directory (default: ./downloads)")
    p_pdf.add_argument("--force-institution", action="store_true", help="Skip Tier 1 OA and use SCU channel")
    p_pdf.add_argument("--headed", action="store_true", help="Use visible browser window for manual gates")
    p_pdf.add_argument("--no-auto-login", action="store_true", help="Disable auto browser popup when SCU session is invalid")
    p_pdf.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # assets
    p_assets = sub.add_parser("assets", help="Probe or download high-res figures and supplementary materials")
    p_assets.add_argument("identifier", help="DOI, PMID, PMCID, arXiv ID, PII, or URL")
    mode_grp = p_assets.add_mutually_exclusive_group()
    mode_grp.add_argument("--probe", action="store_true", help="Probe available figures & supplements (default)")
    mode_grp.add_argument("--download", action="store_true", help="Download matching figures/supplements")
    p_assets.add_argument("--types", help="Comma-separated asset types: figures,supplements")
    p_assets.add_argument("--names", help="Comma-separated filename/label filters")
    p_assets.add_argument("-o", "--output", help="Output directory (default: ./downloads)")
    p_assets.add_argument("--pdf", help="Local PDF path for embedded image fallback extraction")
    p_assets.add_argument("--force-institution", action="store_true", help="Probe/download via SCU browser context")
    p_assets.add_argument("--headed", action="store_true", help="Use visible browser window")
    p_assets.add_argument("--no-auto-login", action="store_true", help="Disable auto browser popup when SCU session is invalid")
    p_assets.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # auth
    p_auth = sub.add_parser("auth", help="Manage persistent SCU institutional browser session")
    p_auth.add_argument("auth_action", choices=("login", "status", "logout"), help="Auth operation")
    p_auth.add_argument("--timeout", type=float, help="Interactive login timeout seconds (default: 300)")
    p_auth.add_argument("--renew", action="store_true", help="Attempt silent CAS renewal during status")
    p_auth.add_argument("--no-renew", action="store_true", help="Legacy flag; silent renewal is disabled by default")
    p_auth.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # open
    p_open = sub.add_parser("open", help="Open paper in visible persistent SCU browser for manual CARSI/checks")
    p_open.add_argument("identifier", help="DOI, PMID, PMCID, arXiv ID, PII, or URL")
    ch_grp = p_open.add_mutually_exclusive_group()
    ch_grp.add_argument("--webvpn", action="store_true", help="Open via SCU WebVPN")
    ch_grp.add_argument("--carsi", action="store_true", help="Open direct URL for CARSI / Institutional Login")
    p_open.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # setup
    p_setup = sub.add_parser("setup", help="Install global Agent skills and run environment diagnostics")
    p_setup.add_argument("--login", action="store_true", help="Also launch interactive SCU login after installing skills")
    p_setup.add_argument("--claude", action="store_true", help="Also install skill into ~/.claude/skills")
    p_setup.add_argument("--codex", action="store_true", help="Also install skill into ~/.codex/skills")
    p_setup.add_argument("--skill-dir", help="Install skill into a custom directory instead of default global paths")
    p_setup.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # install-skill
    p_install_skill = sub.add_parser("install-skill", help="Install literature-retrieval skill into user global directories")
    p_install_skill.add_argument("--claude", action="store_true", help="Also install skill into ~/.claude/skills")
    p_install_skill.add_argument("--codex", action="store_true", help="Also install skill into ~/.codex/skills")
    p_install_skill.add_argument("--skill-dir", help="Custom target skill directory")
    p_install_skill.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # uninstall-skill
    p_uninstall_skill = sub.add_parser("uninstall-skill", help="Remove installed literature-retrieval global skills")
    p_uninstall_skill.add_argument("--skill-dir", help="Custom target skill directory to remove")
    p_uninstall_skill.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    # doctor
    p_doctor = sub.add_parser("doctor", help="Check CLI, browsers, companion tools, global skills, and SCU auth status")
    p_doctor.add_argument("--compact", action="store_true", help="Print single-line compact JSON")

    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args()
    compact = bool(getattr(args, "compact", False))

    handlers = {
        "info": _cmd_info,
        "text": _cmd_text,
        "pdf": _cmd_pdf,
        "assets": _cmd_assets,
        "auth": _cmd_auth,
        "open": _cmd_open,
        "setup": _cmd_setup,
        "install-skill": _cmd_install_skill,
        "uninstall-skill": _cmd_uninstall_skill,
        "doctor": _cmd_doctor,
    }

    try:
        payload, code = asyncio.run(handlers[args.command](args))
    except ValueError as exc:
        payload, code = make_error("input", str(exc)), 1
    except ScuAuthRequiredError as exc:
        payload = make_error(
            "scu_auth_required",
            str(exc),
            hint="请重新运行命令并在自动弹出的 Edge/Chrome 窗口中完成四川大学统一身份认证登录，或手动执行 `litget auth login`。",
        )
        code = 2
    except HumanVerificationRequiredError as exc:
        ident = getattr(args, "identifier", "")
        cmd = args.command if args.command in ("pdf", "text", "assets") else "pdf"
        payload = make_error(
            "human_verification_required",
            str(exc),
            hint=f'检测到人机验证/反爬拦截，请运行 `litget {cmd} "{ident}" --headed` 在可见窗口由本人完成验证。',
            details={"url": exc.url, "reason": exc.reason},
        )
        code = 3
    except BrowserUnavailableError as exc:
        payload, code = make_error("browser_unavailable", str(exc)), 4
    except Exception as exc:
        payload, code = make_error("service", str(exc)), 5

    _print_json(payload, compact=compact)
    sys.exit(code)


if __name__ == "__main__":
    main()
