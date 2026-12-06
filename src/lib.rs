pub mod auth;
pub mod cache;
pub mod cli;
pub mod config;
pub mod identifiers;
pub mod lifecycle;
pub mod markdown;
pub mod metadata;
pub mod models;
pub mod paths;
pub mod pipeline;
pub mod sm2;
pub mod webvpn;
pub mod worker_bridge;

use clap::{error::ErrorKind, Parser};
use serde_json::{json, Value};
use std::ffi::OsString;

use crate::auth::{get_auth_status, logout, perform_login, read_password_from_stdin_or_tty};
use crate::cli::{Cli, Commands};
use crate::config::{load_credentials, save_encrypted_credentials, AppConfig};
use crate::lifecycle::{
    cleanup_stale_old_binary, execute_doctor, execute_init, execute_uninstall, execute_upgrade,
    install_managed_skill, save_onboarding, uninstall_managed_skill,
};
use crate::metadata::{build_l1_response, resolve_paper_l1};
use crate::models::{make_ok, mask_username, redact_json_value, AppError};
use crate::paths::RootPaths;
use crate::pipeline::{execute_assets_l3, execute_open_browser, execute_pdf_l3, execute_text_l2};

/// Execute CLI arguments and return `(json_envelope, exit_code, compact_mode)`.
/// Help/Version requests return `Ok(None)` after printing standard clap help/version text.
pub async fn dispatch_cli<I, T>(itr: I) -> Option<(Value, i32, bool)>
where
    I: IntoIterator<Item = T>,
    T: Into<OsString> + Clone,
{
    let raw_vec: Vec<OsString> = itr.into_iter().map(Into::into).collect();
    let wants_compact = raw_vec.iter().any(|a| a == "--compact");

    // Explicitly reject any attempt to pass plaintext password flags on command line with a clear security hint
    for arg in &raw_vec {
        let s = arg.to_string_lossy();
        if s == "--password" || s.starts_with("--password=") {
            let err = AppError::input_with_hint(
                "安全红线拦截：严禁通过命令行参数明文传递密码（`--password` 已禁用）。",
                "非交互环境请使用管道加 `--password-stdin` 传入密码；交互终端请运行 `scu-litget init` 隐藏输入。",
            );
            return Some((err.to_envelope(), err.exit_code(), wants_compact));
        }
    }

    let cli = match Cli::try_parse_from(raw_vec) {
        Ok(c) => c,
        Err(clap_err) => {
            if matches!(
                clap_err.kind(),
                ErrorKind::DisplayHelp | ErrorKind::DisplayVersion
            ) {
                let _ = clap_err.print();
                return None;
            }
            let err = AppError::input(clap_err.to_string().trim().to_string());
            return Some((err.to_envelope(), err.exit_code(), wants_compact));
        }
    };

    let compact = cli.compact;
    let paths = match RootPaths::resolve() {
        Ok(p) => p,
        Err(e) => return Some((e.to_envelope(), e.exit_code(), compact)),
    };
    cleanup_stale_old_binary(&paths);

    // Hold shared runtime activity lock for all commands except `upgrade` and `uninstall`
    let _activity_guard = match &cli.command {
        Commands::Upgrade(_) | Commands::Uninstall(_) => None,
        _ => paths.acquire_activity_lock().ok(),
    };

    let result = run_command(&paths, cli.command).await;

    // Collect any active password from store/env so output redaction guarantees zero secret echo
    let mut secret_list: Vec<String> = Vec::new();
    if let (Some(creds), _) = load_credentials(&paths, None) {
        if !creds.password.is_empty() {
            secret_list.push(creds.password.clone());
        }
    }

    let (mut envelope, code) = match result {
        Ok(v) => (v, 0),
        Err(err) => {
            let c = err.exit_code();
            (err.to_envelope(), c)
        }
    };
    redact_json_value(&mut envelope, &secret_list);
    Some((envelope, code, compact))
}

async fn run_command(paths: &RootPaths, cmd: Commands) -> Result<Value, AppError> {
    match cmd {
        Commands::Uninstall(_) => execute_uninstall(paths),

        Commands::InstallSkill(args) => {
            let res = install_managed_skill(paths, args.skill_dir.as_deref())?;
            Ok(make_ok(res, None))
        }

        Commands::UninstallSkill(args) => {
            let res = uninstall_managed_skill(paths, args.skill_dir.as_deref())?;
            Ok(make_ok(res, None))
        }

        Commands::Init(args) => {
            let cfg = AppConfig::load(paths)?;
            execute_init(
                paths,
                &cfg,
                args.skip,
                args.force,
                args.no_login,
                &args.browser,
                args.skill_dir.as_deref(),
                args.username.as_deref(),
                args.password_stdin,
                args.install_self,
            )
            .await
        }

        Commands::Upgrade(args) => {
            execute_upgrade(paths, args.local.as_deref(), args.force, &args.browser).await
        }

        Commands::Doctor => {
            let cfg = AppConfig::load(paths)?;
            execute_doctor(paths, &cfg).await
        }

        Commands::Cache(args) => {
            let cfg = AppConfig::load(paths)?;
            if args.action == "clean" {
                let cleaned = cache::clear_cache(paths)?;
                Ok(make_ok(cleaned, None))
            } else {
                let summary = cache::enforce_quota(paths, cfg.cache.max_mb);
                Ok(make_ok(serde_json::to_value(summary).unwrap_or_else(|_| json!({})), None))
            }
        }

        Commands::Auth(args) => {
            let cfg = AppConfig::load(paths)?;
            match args.action.as_str() {
                "status" => {
                    let st = get_auth_status(paths, &cfg, args.renew).await;
                    Ok(make_ok(st, None))
                }
                "save" => {
                    let u = args
                        .username
                        .as_deref()
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .ok_or_else(|| {
                            AppError::input_with_hint(
                                "`scu-litget auth save` 需要指定 `--username <学工号>`。",
                                "示例：`echo <密码> | scu-litget auth save --username 2024xxxxxx --password-stdin`。",
                            )
                        })?;
                    let pwd = read_password_from_stdin_or_tty(args.password_stdin, "密码: ")?;
                    save_encrypted_credentials(paths, u, &pwd, None)?;
                    crate::auth::clear_auth_failure(paths);
                    save_onboarding(paths, "completed");
                    Ok(make_ok(
                        json!({
                            "saved": true,
                            "username": mask_username(u),
                            "credentials_path": paths.credentials_path().display().to_string(),
                        }),
                        None,
                    ))
                }
                "login" => {
                    let pwd_opt = if args.password_stdin {
                        Some(read_password_from_stdin_or_tty(true, "")?)
                    } else {
                        None
                    };
                    let save_pref = if args.save {
                        Some(true)
                    } else if args.no_save {
                        Some(false)
                    } else {
                        None
                    };
                    let res = perform_login(
                        paths,
                        &cfg,
                        args.username.as_deref(),
                        pwd_opt,
                        crate::auth::is_interactive_tty(),
                        save_pref,
                    )
                    .await?;
                    save_onboarding(paths, "completed");
                    Ok(make_ok(res, None))
                }
                "logout" => Ok(make_ok(logout(paths, args.forget), None)),
                other => Err(AppError::input(format!("未知认证子命令：{other}"))),
            }
        }

        Commands::Info(args) => {
            let cfg = AppConfig::load(paths)?;
            let (rec, from_cache) =
                resolve_paper_l1(&args.identifier, paths, &cfg, args.refresh).await?;
            Ok(build_l1_response(paths, &rec, from_cache))
        }

        Commands::Text(args) => {
            let cfg = AppConfig::load(paths)?;
            execute_text_l2(
                &args.identifier,
                paths,
                &cfg,
                args.outline,
                args.lines.as_deref(),
                args.sections.as_deref(),
                args.full,
                args.max_chars,
                args.output.as_deref(),
                args.refresh,
                args.headed,
                !args.no_auto_login,
            )
            .await
        }

        Commands::Assets(args) => {
            let cfg = AppConfig::load(paths)?;
            execute_assets_l3(
                &args.identifier,
                paths,
                &cfg,
                args.download || args.all,
                args.all,
                args.ids.as_deref(),
                args.types.as_deref(),
                args.names.as_deref(),
                args.output.as_deref(),
                args.refresh,
                args.headed,
                !args.no_auto_login,
            )
            .await
        }

        Commands::Pdf(args) => {
            let cfg = AppConfig::load(paths)?;
            execute_pdf_l3(
                &args.identifier,
                paths,
                &cfg,
                args.output.as_deref(),
                args.refresh,
                args.headed,
                !args.no_auto_login,
            )
            .await
        }

        Commands::Open(args) => {
            let cfg = AppConfig::load(paths)?;
            execute_open_browser(&args.identifier, paths, &cfg, args.webvpn, args.carsi).await
        }
    }
}
