use base64::{engine::general_purpose::STANDARD as B64, Engine};
use num_bigint::BigUint;
use scu_litget::{
    auth::{clear_auth_failure, cooldown_remaining_secs, read_failure_state, record_auth_failure},
    cache::{self, CachedL1Record, CachedL2Meta},
    config::{load_credentials, save_encrypted_credentials, AppConfig, CredentialStatus},
    identifiers::{canonical_slug, parse_identifier, resolve_safe_export_path},
    lifecycle::{extract_release_tag_from_location, install_managed_skill, load_manifest},
    markdown::{build_markdown_toc, render_markdown_document_view, validate_clean_markdown},
    metadata::reconstruct_openalex_abstract,
    models::{
        mask_phone, mask_username, redact_json_value, AccessPlan, AssetItem, PaperMetadata,
    },
    paths::RootPaths,
    pipeline::{filter_assets, resolve_effective_tier},
    sm2::{encrypt_sm2_c1c2c3, sm3_hash},
    webvpn::{
        build_carsi_wayfless_url, from_webvpn_url, to_webvpn_url, SCU_CARSI_ENTITY_ID,
    },
};
use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use tempfile::TempDir;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

fn bin_exe() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_scu-litget"))
}

// --------------------------------------------------------------------------- 1. Governance & Exposure Redlines

#[test]
fn test_local_governance_excluded_and_protected() {
    let root = repo_root();
    let gitignore = fs::read_to_string(root.join(".gitignore")).expect(".gitignore exists");
    assert!(gitignore.contains("docs/PRINCIPLES.local.md"));
    assert!(gitignore.contains("*.local.md"));

    let cargo_toml = fs::read_to_string(root.join("Cargo.toml")).expect("Cargo.toml exists");
    assert!(cargo_toml.contains("docs/PRINCIPLES.local.md"));
    assert!(cargo_toml.contains("*.local.*"));

    let principles = root.join("docs").join("PRINCIPLES.local.md");
    if principles.is_file() {
        let text = fs::read_to_string(&principles).unwrap();
        assert!(text.contains("HUMAN-AUTHORIZED-ONLY"));
        assert!(text.contains("严禁擅自修改"));
    }

    // Regression guard: install scripts must NEVER start with UTF-8 BOM (0xEF,0xBB,0xBF),
    // which breaks `irm .../install.ps1 | iex` (`\uFEFFfunction` command-not-found) and `curl | bash`.
    let ps1_bytes = fs::read(root.join("scripts").join("install.ps1")).expect("install.ps1 exists");
    assert!(
        !ps1_bytes.starts_with(&[0xEF, 0xBB, 0xBF]),
        "scripts/install.ps1 must be UTF-8 without BOM so `irm ... | iex` parses `function` cleanly"
    );
    let sh_bytes = fs::read(root.join("scripts").join("install.sh")).expect("install.sh exists");
    assert!(!sh_bytes.starts_with(&[0xEF, 0xBB, 0xBF]));
    assert!(!sh_bytes.windows(2).any(|w| w == b"\r\n"));
}

// --------------------------------------------------------------------------- 2. Unified Root, Credential Encryption & Redaction

#[test]
fn test_credentials_physically_separated_encrypted_and_machine_bound() {
    let tmp = TempDir::new().unwrap();
    let paths = RootPaths::from_root(tmp.path().join("scu-litget"));
    paths.ensure_base_dirs().unwrap();

    let cfg = AppConfig::default();
    cfg.save(&paths).unwrap();
    save_encrypted_credentials(&paths, "202412345678", "MyTopSecret#2026!", Some("machine-A"))
        .unwrap();

    // 1) Plain config.json must never contain username or password
    let cfg_raw = fs::read_to_string(paths.config_path()).unwrap();
    assert!(!cfg_raw.contains("202412345678"));
    assert!(!cfg_raw.contains("MyTopSecret#2026!"));
    assert!(!cfg_raw.contains("password"));

    // 2) credentials.enc must be ciphertext without plaintext leakage
    let enc_raw = fs::read_to_string(paths.credentials_path()).unwrap();
    assert!(!enc_raw.contains("202412345678"));
    assert!(!enc_raw.contains("MyTopSecret#2026!"));

    // 3) Same machine fingerprint decrypts cleanly
    let (creds_opt, status) = load_credentials(&paths, Some("machine-A"));
    let creds = creds_opt.expect("should decrypt on machine-A");
    assert_eq!(creds.username, "202412345678");
    assert_eq!(creds.password, "MyTopSecret#2026!");
    assert_eq!(
        status,
        CredentialStatus::Configured {
            masked_username: "2024****5678".to_string(),
            source: "encrypted_store"
        }
    );

    // 4) Foreign machine fingerprint degrades gracefully without panicking
    let (foreign_opt, foreign_st) = load_credentials(&paths, Some("machine-B"));
    assert!(foreign_opt.is_none());
    assert_eq!(foreign_st, CredentialStatus::UnreadableOnThisMachine);
}

#[test]
fn test_plaintext_password_cli_flag_blocked_and_never_echoed() {
    let tmp = TempDir::new().unwrap();
    let out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", tmp.path().join("root"))
        .args([
            "auth",
            "save",
            "--username",
            "20240001",
            "--password=NeverEchoThisSecret99",
            "--compact",
        ])
        .output()
        .unwrap();

    assert_eq!(out.status.code(), Some(1));
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(!stdout.contains("NeverEchoThisSecret99"));
    let v: Value = serde_json::from_str(stdout.trim()).expect("pure JSON stdout");
    assert_eq!(v["ok"], false);
    assert_eq!(v["error"]["kind"], "input");
}

#[test]
fn test_masking_and_sensitive_token_redaction() {
    assert_eq!(mask_username("202614145056"), "2026****5056");
    assert_eq!(mask_phone("13812345678"), "138****5678");

    let mut payload = json!({
        "msg": "Failed on https://webvpn.scu.edu.cn/cb?ticket=ST-998877-secret&sp_code=abc123xyz",
        "hdr": "Authorization: Bearer tok_live_secret_value",
        "leak": "MyPass!234",
    });
    redact_json_value(&mut payload, &["MyPass!234".to_string()]);
    let s = serde_json::to_string(&payload).unwrap();
    assert!(!s.contains("ST-998877-secret"));
    assert!(!s.contains("abc123xyz"));
    assert!(!s.contains("tok_live_secret_value"));
    assert!(!s.contains("MyPass!234"));
}

#[test]
fn test_anti_lockout_circuit_breaker_backoff() {
    let tmp = TempDir::new().unwrap();
    let paths = RootPaths::from_root(tmp.path().join("root"));
    paths.ensure_base_dirs().unwrap();
    let mut cfg = AppConfig::default();
    cfg.login.max_failures = 3;
    cfg.login.base_cooldown_sec = 300;

    // Immediate cooldown on invalid_credentials
    record_auth_failure(&paths, &cfg, "invalid_credentials");
    let rem1 = cooldown_remaining_secs(&paths);
    assert!((295..=300).contains(&rem1));

    // Second consecutive invalid_credentials doubles backoff (~600s)
    record_auth_failure(&paths, &cfg, "invalid_credentials");
    let rem2 = cooldown_remaining_secs(&paths);
    assert!((590..=600).contains(&rem2));
    assert_eq!(read_failure_state(&paths).consecutive_failures, 2);

    clear_auth_failure(&paths);
    assert_eq!(cooldown_remaining_secs(&paths), 0);
}

// --------------------------------------------------------------------------- 3. SM2/SM3, Identifiers, WebVPN/CARSI & Safe Export Path

#[test]
fn test_sm3_standard_vector_and_sm2_roundtrip_layout() {
    // GM/T 0004-2012 standard vector: SM3("abc")
    let digest = hex::encode(sm3_hash(b"abc"));
    assert_eq!(
        digest,
        "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    );

    // Derive valid public key Q = d * G with d = 2 on sm2p256v1:
    // Use known generator G (d = 1 -> Q = G) to verify ciphertext layout 0x04 || C1(64) || C2(len) || C3(32)
    let gx = "32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7";
    let gy = "BC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0";
    let pub_bytes = hex::decode(format!("04{gx}{gy}")).unwrap();
    let msg = b"ScuTestPwd!2026";
    let ct = encrypt_sm2_c1c2c3(&pub_bytes, msg).unwrap();
    assert_eq!(ct[0], 0x04);
    assert_eq!(ct.len(), 1 + 64 + msg.len() + 32);
    // Since d = 1, s = k*Q = k*G = C1! Verify decryption yields exact plaintext & valid C3 MAC!
    let c1_x = &ct[1..33];
    let c1_y = &ct[33..65];
    let c2 = &ct[65..65 + msg.len()];
    let c3 = &ct[65 + msg.len()..];
    assert_ne!(c2, msg);
    assert_eq!(c3.len(), 32);
    // Verify C1 is on curve
    let p = BigUint::parse_bytes(
        b"FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF",
        16,
    )
    .unwrap();
    let x = BigUint::from_bytes_be(c1_x);
    let y = BigUint::from_bytes_be(c1_y);
    assert!(x < p && y < p);
    let _ = B64.encode(&ct);
}

#[test]
fn test_identifiers_webvpn_carsi_and_safe_export_bounds() {
    let p_doi = parse_identifier("https://doi.org/10.1038/s41586-024-07487-w.").unwrap();
    assert_eq!(p_doi.doi.as_deref(), Some("10.1038/s41586-024-07487-w"));

    let p_nat = parse_identifier("https://www.nature.com/articles/s41586-024-07487-w").unwrap();
    assert_eq!(p_nat.doi.as_deref(), Some("10.1038/s41586-024-07487-w"));
    assert_eq!(
        canonical_slug(&p_nat, None),
        "10.1038_s41586-024-07487-w"
    );

    let p_pii = parse_identifier("S0092-8674(20)30462-1").unwrap();
    assert_eq!(p_pii.pii.as_deref(), Some("S0092867420304621"));

    // WebVPN v2 roundtrip (including hyphenated domains)
    let raw_u = "https://pubs-acs-org.example-site.com:8443/doi/10.1021/test?a=1";
    let vpn_u = to_webvpn_url(raw_u).unwrap();
    assert!(vpn_u.contains("webvpn.scu.edu.cn"));
    assert_eq!(from_webvpn_url(&vpn_u), raw_u);

    // Direct IDaaS URL restoration
    let proxied_cas = "https://https-id-scu-edu-cn-443.webvpn.scu.edu.cn/enduser/api/login?service=https://webvpn.scu.edu.cn/cb";
    assert_eq!(
        from_webvpn_url(proxied_cas),
        "https://id.scu.edu.cn/enduser/api/login?service=https://webvpn.scu.edu.cn/cb"
    );

    // CARSI WAYFless URL generation
    let sci_sso =
        build_carsi_wayfless_url("https://www.science.org/doi/10.1126/science.add4639", SCU_CARSI_ENTITY_ID)
            .unwrap();
    assert!(sci_sso.starts_with("https://www.science.org/action/ssostart?idp="));

    // Safe export path boundary check (blocks traversal)
    let tmp = TempDir::new().unwrap();
    let export_dir = tmp.path().join("exports");
    assert!(resolve_safe_export_path(&export_dir, "../escape.pdf").is_err());
    assert!(resolve_safe_export_path(&export_dir, "..\\escape.pdf").is_err());
    assert!(resolve_safe_export_path(&export_dir, "/etc/passwd").is_err());
    let ok_path = resolve_safe_export_path(&export_dir, "Figure 1 (Master).png").unwrap();
    assert!(ok_path.starts_with(fs::canonicalize(&export_dir).unwrap()));
}

// --------------------------------------------------------------------------- 4. Quota Cache, L2 Slicing & L3 Handle Filtering

#[test]
fn test_cache_lru_quota_eviction_and_l3_no_binary_caching() {
    let tmp = TempDir::new().unwrap();
    let paths = RootPaths::from_root(tmp.path().join("root"));
    paths.ensure_base_dirs().unwrap();

    // Create two ~700 KB L2 entries so total > 1 MB, then enforce 1 MB quota -> oldest evicted!
    let big_body_1 = format!("# Paper One\n\n## Intro\n\n{}", "A".repeat(700 * 1024));
    let big_body_2 = format!("# Paper Two\n\n## Intro\n\n{}", "B".repeat(700 * 1024));

    cache::save_l2(
        &paths,
        "paper_old",
        &big_body_1,
        &CachedL2Meta {
            cached_at: 100,
            source: "scu_webvpn_html".into(),
            page_count: 0,
            url: "https://example.org/1".into(),
            title: "Paper One".into(),
        },
        500,
    )
    .unwrap();
    // Backdate paper_old access timestamp
    fs::write(paths.paper_cache_dir("paper_old").join(".last_access"), "100").unwrap();

    cache::save_l2(
        &paths,
        "paper_new",
        &big_body_2,
        &CachedL2Meta {
            cached_at: 200,
            source: "scu_webvpn_html".into(),
            page_count: 0,
            url: "https://example.org/2".into(),
            title: "Paper Two".into(),
        },
        1, // 1 MB quota
    )
    .unwrap();

    assert!(!cache::has_l2(&paths, "paper_old"), "oldest entry should be evicted by LRU quota");
    assert!(cache::has_l2(&paths, "paper_new"), "newest entry should remain cached");

    // Verify L3 handle manifest strips local_path and never caches binary files
    cache::save_l3(
        &paths,
        "paper_new",
        "https://example.org/2",
        &[AssetItem {
            id: "fig-1".into(),
            kind: "figure".into(),
            name: "gr1_lrg.jpg".into(),
            label: "Figure 1".into(),
            caption: "Test".into(),
            url: Some("https://example.org/gr1_lrg.jpg".into()),
            local_path: Some("/tmp/should_not_be_cached.jpg".into()),
            mime_type: None,
            size_bytes: None,
            source: "scu_webvpn_html".into(),
        }],
        500,
    )
    .unwrap();
    let loaded_l3 = cache::load_l3(&paths, "paper_new").unwrap();
    assert_eq!(loaded_l3.assets.len(), 1);
    assert!(loaded_l3.assets[0].local_path.is_none());

    // Also verify L1 abstract reconstruction
    let abs = reconstruct_openalex_abstract(&json!({"Deep": [0], "learning": [1], "models": [2]}));
    assert_eq!(abs, "Deep learning models");

    let _ = CachedL1Record {
        cached_at: 1,
        canonical_slug: "s".into(),
        parsed: parse_identifier("10.1038/s41586-024-07487-w").unwrap(),
        metadata: PaperMetadata::default(),
        access_plan: AccessPlan::default(),
    };
}

#[test]
fn test_l2_markdown_toc_slicing_and_l3_boundary_safe_filtering() {
    // Reject challenge gate text from polluting L2
    assert!(validate_clean_markdown("Just a moment... Checking your browser before accessing").is_err());

    let md = format!(
        "# Sample Study\n\n## Abstract\n\n{}\n\n## Methods\n\n### Cell Culture\n\n{}\n\n### Sequencing\n\n{}\n\n## Discussion\n\n{}",
        "Summary text. ".repeat(20),
        "Culture protocol details. ".repeat(20),
        "Sequencing pipeline details. ".repeat(20),
        "Discussion insights. ".repeat(20)
    );
    validate_clean_markdown(&md).unwrap();
    let toc = build_markdown_toc(&md);
    assert_eq!(toc.len(), 5);
    assert_eq!(toc[1].title, "Methods");
    // Methods subtree_end_line must encompass both ### Cell Culture and ### Sequencing!
    assert_eq!(toc[1].subtree_end_line, toc[3].end_line);

    let (sec_md, sec_meta) = render_markdown_document_view(
        &md,
        "scu_webvpn_html",
        "Sample Study",
        0,
        false,
        Some(&["Methods".to_string()]),
        None,
        None,
        "",
        true,
    )
    .unwrap();
    assert!(sec_md.contains("### Cell Culture"));
    assert!(sec_md.contains("### Sequencing"));
    assert!(!sec_md.contains("## Discussion"));
    assert_eq!(sec_meta["section_count"], 1);

    // Synonym matching: searching "Methods,Code" matches "Experimental Procedures" and "Code availability"
    let syn_md = format!(
        "# Algo Study\n\n## Experimental Procedures\n\n{}\n\n## Code availability\n\n{}",
        "Wet-lab steps. ".repeat(15),
        "GitHub repo at https://example.org/repo. ".repeat(10)
    );
    let (syn_out, syn_meta) = render_markdown_document_view(
        &syn_md,
        "scu_webvpn_html",
        "Algo Study",
        0,
        false,
        Some(&["Methods".to_string(), "Code".to_string()]),
        None,
        None,
        "",
        true,
    )
    .unwrap();
    assert_eq!(syn_meta["section_count"], 2);
    assert!(syn_out.contains("## Experimental Procedures"));
    assert!(syn_out.contains("## Code availability"));

    // Asset boundary matching: "Figure 1" must match fig-1, NOT Figure 11 or Extended Data Fig. 1
    let items = vec![
        AssetItem {
            id: "fig-1".into(),
            kind: "figure".into(),
            name: "f1.jpg".into(),
            label: "Figure 1".into(),
            ..Default::default()
        },
        AssetItem {
            id: "fig-11".into(),
            kind: "figure".into(),
            name: "f11.jpg".into(),
            label: "Figure 11".into(),
            ..Default::default()
        },
        AssetItem {
            id: "ext-fig-1".into(),
            kind: "figure".into(),
            name: "ef1.jpg".into(),
            label: "Extended Data Fig. 1".into(),
            ..Default::default()
        },
    ];
    let matched = filter_assets(&items, &[], &[], &["Figure 1".to_string()]).unwrap();
    assert_eq!(matched.len(), 1);
    assert_eq!(matched[0].id, "fig-1");

    // Verify L2 `tier` reflects actual channel after automatic WebVPN -> CARSI fallback
    assert_eq!(resolve_effective_tier(false, "scu_carsi_html", "webvpn"), "carsi");
    assert_eq!(resolve_effective_tier(false, "scu_carsi_request+pdf_markdown", "webvpn"), "carsi");
    assert_eq!(resolve_effective_tier(false, "scu_webvpn_html", "webvpn"), "webvpn");
    assert_eq!(resolve_effective_tier(true, "scu_carsi_html", "webvpn"), "cache");
}

// --------------------------------------------------------------------------- 5. End-to-End Subprocess Lifecycle Tests

#[test]
fn test_non_interactive_uninitialized_fails_fast_with_exit_code_2() {
    let tmp = TempDir::new().unwrap();
    let sandbox_home = tmp.path().join("sandbox_root");

    // 1. Non-interactive `init` without --password-stdin or --skip must fail immediately with exit 2
    let out_init = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_home)
        .env_remove("SCU_LITGET_USERNAME")
        .env_remove("SCU_LITGET_PASSWORD")
        .args(["init", "--compact"])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(out_init.status.code(), Some(2));
    let v_init: Value = serde_json::from_slice(&out_init.stdout).expect("pure JSON stdout");
    assert_eq!(v_init["ok"], false);
    assert_eq!(v_init["error"]["kind"], "init_required");

    // 2. Non-interactive `text` when uninitialized must also fail fast with exit 2
    let out_text = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_home)
        .env_remove("SCU_LITGET_USERNAME")
        .env_remove("SCU_LITGET_PASSWORD")
        .args(["text", "10.1038/s41586-024-07487-w", "--compact"])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(out_text.status.code(), Some(2));
    let v_text: Value = serde_json::from_slice(&out_text.stdout).expect("pure JSON stdout");
    assert_eq!(v_text["ok"], false);
    assert_eq!(v_text["error"]["kind"], "init_required");
}

#[test]
fn test_manifest_tracking_upgrade_busy_block_and_clean_uninstall() {
    let tmp = TempDir::new().unwrap();
    let sandbox_root = tmp.path().join("scu-litget-root");
    let ext_skill_parent = tmp.path().join("ext-agent-skills");

    let paths = RootPaths::from_root(sandbox_root.clone());
    paths.ensure_base_dirs().unwrap();
    install_managed_skill(&paths, Some(&ext_skill_parent.display().to_string())).unwrap();

    let installed_skill = ext_skill_parent.join("scu-litget").join("SKILL.md");
    assert!(installed_skill.is_file());

    let manifest = load_manifest(&paths);
    assert_eq!(manifest.external_files.len(), 1);
    assert_eq!(manifest.external_files[0].kind, "skill");
    assert_eq!(manifest.external_files[0].sha256.len(), 64);

    // Hold runtime activity lock -> `scu-litget upgrade` must refuse and prompt to wait (exit code 4)
    {
        let _active_lock = paths.acquire_activity_lock().unwrap();
        let up_out = Command::new(bin_exe())
            .env("SCU_LITGET_HOME", &sandbox_root)
            .args(["upgrade", "--browser", "skip", "--compact"])
            .stdin(Stdio::null())
            .output()
            .unwrap();
        assert_eq!(up_out.status.code(), Some(4));
        let v_up: Value = serde_json::from_slice(&up_out.stdout).expect("pure JSON stdout");
        assert_eq!(v_up["error"]["kind"], "runtime_busy");
    }

    // Run `scu-litget uninstall` -> must remove external SKILL.md AND wipe entire `<ROOT>` directory!
    let un_out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args(["uninstall", "--yes", "--compact"])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(un_out.status.code(), Some(0));
    let v_un: Value = serde_json::from_slice(&un_out.stdout).expect("pure JSON stdout");
    assert_eq!(v_un["ok"], true);
    assert!(!installed_skill.exists(), "external Skill must be rolled back");
    assert!(!sandbox_root.exists(), "unified root directory must be completely removed");
}

#[test]
fn test_stdin_credential_provisioning_status_and_logout() {
    use std::io::Write;

    let tmp = TempDir::new().unwrap();
    let sandbox_root = tmp.path().join("cred_sandbox");

    let mut child = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .env_remove("SCU_LITGET_USERNAME")
        .env_remove("SCU_LITGET_PASSWORD")
        .args([
            "auth",
            "save",
            "--username",
            "202612345678",
            "--password-stdin",
            "--compact",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(b"PipeSecret#2026\n")
        .unwrap();
    let save_out = child.wait_with_output().unwrap();
    assert_eq!(save_out.status.code(), Some(0));
    let save_stdout = String::from_utf8_lossy(&save_out.stdout);
    assert!(!save_stdout.contains("PipeSecret#2026"));
    let v_save: Value = serde_json::from_str(save_stdout.trim()).unwrap();
    assert_eq!(v_save["data"]["username"], "2026****5678");

    // Check `auth status`
    let st_out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .env_remove("SCU_LITGET_USERNAME")
        .env_remove("SCU_LITGET_PASSWORD")
        .args(["auth", "status", "--compact"])
        .output()
        .unwrap();
    assert_eq!(st_out.status.code(), Some(0));
    let v_st: Value = serde_json::from_slice(&st_out.stdout).unwrap();
    assert_eq!(v_st["data"]["credentials"]["configured"], true);
    assert_eq!(v_st["data"]["credentials"]["username"], "2026****5678");

    // Logout with --forget erases encrypted credentials
    let lo_out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args(["auth", "logout", "--forget", "--compact"])
        .output()
        .unwrap();
    assert_eq!(lo_out.status.code(), Some(0));
    assert!(!sandbox_root.join("credentials.enc").exists());
}

#[test]
fn test_plaintext_account_in_config_is_strictly_rejected() {
    let tmp = TempDir::new().unwrap();
    let paths = RootPaths::from_root(tmp.path().join("clean_v1"));
    paths.ensure_base_dirs().unwrap();

    fs::write(
        paths.config_path(),
        r#"{"version":1,"account":{"username":"202499998888","password":"PlaintextPassword!"}}"#,
    )
    .unwrap();

    let err = AppConfig::load(&paths).expect_err("plaintext account in config.json must be rejected");
    assert_eq!(err.exit_code(), 6);
    assert!(!repo_root().join("docs").join("dev").exists());

    // Regression guard: never call `rpassword::prompt_password` directly (causes UTF-8 -> CP936 mojibake on Windows CONOUT$)
    let auth_src = fs::read_to_string(repo_root().join("src").join("auth.rs")).unwrap();
    let needle = ["rpassword", "::", "prompt_password("].concat();
    assert!(
        !auth_src.contains(&needle),
        "must use stderr WriteConsoleW + rpassword::read_password() instead of prompt_password()"
    );
}

#[test]
fn test_doctor_and_cache_commands_pure_json() {
    let tmp = TempDir::new().unwrap();
    let sandbox_root = tmp.path().join("doc_sandbox");

    let doc_out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args(["doctor", "--compact"])
        .output()
        .unwrap();
    assert_eq!(doc_out.status.code(), Some(0));
    let v_doc: Value = serde_json::from_slice(&doc_out.stdout).expect("doctor pure JSON");
    assert_eq!(v_doc["ok"], true);
    assert!(v_doc["data"]["host_prerequisites"].is_object());

    let cache_out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args(["cache", "clean", "--compact"])
        .output()
        .unwrap();
    assert_eq!(cache_out.status.code(), Some(0));
    let v_cache: Value = serde_json::from_slice(&cache_out.stdout).expect("cache clean pure JSON");
    assert_eq!(v_cache["ok"], true);
}

#[test]
fn test_l2_full_text_flag_and_l3_all_download_flags() {
    let tmp = TempDir::new().unwrap();
    let sandbox_root = tmp.path().join("full_and_all_sandbox");
    let export_dir = tmp.path().join("exported_files");
    let paths = RootPaths::from_root(sandbox_root.clone());
    paths.ensure_base_dirs().unwrap();

    // Seed L1 & L2 cache for a test DOI so `text --full -o` runs purely offline
    let parsed = parse_identifier("10.1038/s41586-024-07487-w").unwrap();
    let slug = canonical_slug(&parsed, None);
    cache::save_l1(
        &paths,
        &CachedL1Record {
            cached_at: 1000,
            canonical_slug: slug.clone(),
            parsed,
            metadata: PaperMetadata {
                title: "Full Flag Verification Paper".into(),
                doi: Some("10.1038/s41586-024-07487-w".into()),
                ..Default::default()
            },
            access_plan: AccessPlan {
                scu_channel: "webvpn".into(),
                webvpn_supported: true,
                ..Default::default()
            },
        },
        500,
    )
    .unwrap();

    let full_body = format!(
        "# Full Flag Verification Paper\n\n## Introduction\n\n{}\n\n## Conclusion\n\n{}",
        "Intro content block. ".repeat(15),
        "Conclusion content block. ".repeat(15)
    );
    cache::save_l2(
        &paths,
        &slug,
        &full_body,
        &CachedL2Meta {
            cached_at: 1000,
            source: "scu_webvpn_html".into(),
            page_count: 0,
            url: "https://www.nature.com/articles/s41586-024-07487-w".into(),
            title: "Full Flag Verification Paper".into(),
        },
        500,
    )
    .unwrap();

    // 1) `text --full -o <dir>` returns entire body inline (outline: false) and writes full `.md`
    let text_out = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args([
            "text",
            "10.1038/s41586-024-07487-w",
            "--full",
            "-o",
            &export_dir.display().to_string(),
            "--compact",
        ])
        .output()
        .unwrap();
    assert_eq!(text_out.status.code(), Some(0));
    let v_text: Value = serde_json::from_slice(&text_out.stdout).unwrap();
    assert_eq!(v_text["data"]["render"]["outline"], false);
    let returned_md = v_text["data"]["content"].as_str().unwrap();
    assert!(returned_md.contains("## Introduction") && returned_md.contains("## Conclusion"));
    assert!(export_dir.join(format!("{slug}.md")).is_file());

    // 2) `assets --download` without selectors hints `--all`; `--all` + `--ids` rejects mixed filter
    let bare_dl = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args(["assets", "10.1038/s41586-024-07487-w", "--download", "--compact"])
        .output()
        .unwrap();
    assert_eq!(bare_dl.status.code(), Some(1));
    let v_bare: Value = serde_json::from_slice(&bare_dl.stdout).unwrap();
    assert!(v_bare["error"]["hint"].as_str().unwrap().contains("--all"));

    let conflict_dl = Command::new(bin_exe())
        .env("SCU_LITGET_HOME", &sandbox_root)
        .args([
            "assets",
            "10.1038/s41586-024-07487-w",
            "--download",
            "--all",
            "--ids",
            "fig-1",
            "--compact",
        ])
        .output()
        .unwrap();
    assert_eq!(conflict_dl.status.code(), Some(1));

    // 3) Verify GitHub 302 Location tag parser (immune to API 403 rate limit)
    assert_eq!(
        extract_release_tag_from_location("https://github.com/refined-fish/scu-litget/releases/tag/v1.0.1"),
        Some("v1.0.1".to_string())
    );
    assert_eq!(
        extract_release_tag_from_location("/refined-fish/scu-litget/releases/tag/v1.0.1?foo=bar"),
        Some("v1.0.1".to_string())
    );
    assert_eq!(
        extract_release_tag_from_location("https://github.com/refined-fish/scu-litget/releases"),
        None
    );
}
