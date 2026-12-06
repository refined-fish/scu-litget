use clap::{Args, Parser, Subcommand};

#[derive(Debug, Parser)]
#[command(
    name = "scu-litget",
    version,
    about = "Sichuan University institutional academic literature retrieval CLI (WebVPN / CARSI)."
)]
pub struct Cli {
    /// Output single-line compact UTF-8 JSON
    #[arg(long, global = true)]
    pub compact: bool,

    #[command(subcommand)]
    pub command: Commands,
}

#[derive(Debug, Subcommand)]
pub enum Commands {
    /// [L1] Resolve article metadata, abstract, resource overview, and SCU channel routing card
    Info(InfoArgs),

    /// [L2] Cache full-text Markdown and return section outline or line/section slices
    Text(TextArgs),

    /// [L3] Probe figure/supplement/PDF handle manifests or export selected items safely
    Assets(AssetsArgs),

    /// [L3] Export a validated publisher PDF to the target directory
    Pdf(PdfArgs),

    /// Open article in a visible desktop browser window for manual institutional binding or verification
    Open(OpenArgs),

    /// Manage SCU institutional authentication session and encrypted credentials
    Auth(AuthArgs),

    /// Verify host prerequisites, provision private runtime, and initialize SCU credentials
    #[command(visible_alias = "onboard", visible_alias = "setup")]
    Init(InitArgs),

    /// Incrementally update components, sync Skill, and clean deprecated artifacts (blocks if running)
    #[command(visible_alias = "update")]
    Upgrade(UpgradeArgs),

    /// Terminate managed processes, roll back external manifest entries, and remove root directory
    Uninstall(UninstallArgs),

    /// Inspect host prerequisites, private runtime, browser engine, session, and cache health
    Doctor,

    /// Inspect or clean the quota-managed local metadata/text cache (default 500 MB)
    Cache(CacheArgs),

    /// Deploy the managed Agent Skill and record its SHA256 in manifest.json
    InstallSkill(SkillArgs),

    /// Remove the managed Agent Skill recorded in manifest.json
    UninstallSkill(SkillArgs),
}

#[derive(Debug, Args)]
pub struct InfoArgs {
    /// Concrete article URL, DOI, PMID, PMCID, or Elsevier PII
    pub identifier: String,

    /// Force refreshing the L1 metadata cache
    #[arg(long, visible_alias = "no-cache")]
    pub refresh: bool,
}

#[derive(Debug, Args)]
pub struct TextArgs {
    /// Concrete article URL, DOI, PMID, PMCID, or Elsevier PII
    pub identifier: String,

    /// Return section headings and 1-based line ranges (default when no slice/full flag is set)
    #[arg(long)]
    pub outline: bool,

    /// 1-based inclusive line slice from cached Markdown (e.g. 120:260)
    #[arg(long)]
    pub lines: Option<String>,

    /// Comma-separated section title filters (e.g. "Methods,Discussion")
    #[arg(long)]
    pub sections: Option<String>,

    /// Return the entire cached Markdown body inline
    #[arg(long)]
    pub full: bool,

    /// Truncate returned text to at most N characters
    #[arg(long)]
    pub max_chars: Option<usize>,

    /// Optional target directory to also export the Markdown file safely
    #[arg(short = 'o', long = "output")]
    pub output: Option<String>,

    /// Force re-fetching and refreshing the L2 full-text cache
    #[arg(long, visible_alias = "no-cache")]
    pub refresh: bool,

    /// Launch visible browser window for manual verification on desktop systems
    #[arg(long)]
    pub headed: bool,

    /// Disable automatic credential login (only attempt lossless SSO session renewal)
    #[arg(long)]
    pub no_auto_login: bool,
}

#[derive(Debug, Args)]
pub struct AssetsArgs {
    /// Concrete article URL, DOI, PMID, PMCID, or Elsevier PII
    pub identifier: String,

    /// Probe available handles only (default when --download / --all is omitted)
    #[arg(long, conflicts_with_all = ["download", "all"])]
    pub probe: bool,

    /// Export matching handles into the target directory (-o)
    #[arg(long)]
    pub download: bool,

    /// Export ALL probed assets (PDF, high-res figures, and supplements) into the target directory (-o)
    #[arg(long)]
    pub all: bool,

    /// Comma-separated asset handle IDs (e.g. "fig-1,supp-1,pdf-main")
    #[arg(long, visible_alias = "id")]
    pub ids: Option<String>,

    /// Comma-separated asset categories: pdf,figures,supplements,tables
    #[arg(long)]
    pub types: Option<String>,

    /// Comma-separated label or filename filters (e.g. "Figure 1,Extended Data Fig. 1")
    #[arg(long)]
    pub names: Option<String>,

    /// Target directory for exported files (default: ./downloads)
    #[arg(short = 'o', long = "output")]
    pub output: Option<String>,

    /// Force re-probing and refreshing the L3 handle manifest
    #[arg(long, visible_alias = "no-cache")]
    pub refresh: bool,

    /// Launch visible browser window for manual verification on desktop systems
    #[arg(long)]
    pub headed: bool,

    /// Disable automatic credential login
    #[arg(long)]
    pub no_auto_login: bool,
}

#[derive(Debug, Args)]
pub struct PdfArgs {
    /// Concrete article URL, DOI, PMID, PMCID, or Elsevier PII
    pub identifier: String,

    /// Target directory for the exported PDF file (default: ./downloads)
    #[arg(short = 'o', long = "output")]
    pub output: Option<String>,

    /// Re-download even if a valid PDF already exists at the target path
    #[arg(long, visible_alias = "no-cache")]
    pub refresh: bool,

    /// Launch visible browser window for manual verification on desktop systems
    #[arg(long)]
    pub headed: bool,

    /// Disable automatic credential login
    #[arg(long)]
    pub no_auto_login: bool,
}

#[derive(Debug, Args)]
pub struct OpenArgs {
    /// Concrete article URL, DOI, PMID, PMCID, or Elsevier PII
    pub identifier: String,

    /// Open through SCU WebVPN channel
    #[arg(long, conflicts_with = "carsi")]
    pub webvpn: bool,

    /// Open through CARSI institutional login channel
    #[arg(long)]
    pub carsi: bool,
}

#[derive(Debug, Args)]
pub struct AuthArgs {
    /// Operation: status, login, save, or logout
    #[arg(value_parser = ["status", "login", "save", "logout"])]
    pub action: String,

    /// SCU account ID (student/staff number) for login or save
    #[arg(long)]
    pub username: Option<String>,

    /// Read password from stdin (first line); plaintext password flags are strictly forbidden
    #[arg(long)]
    pub password_stdin: bool,

    /// Persist credentials into encrypted store after successful login
    #[arg(long)]
    pub save: bool,

    /// Do not persist credentials after interactive login
    #[arg(long, conflicts_with = "save")]
    pub no_save: bool,

    /// With logout: also erase encrypted credentials
    #[arg(long)]
    pub forget: bool,

    /// With status: attempt lossless SSO renewal if WebVPN session expired
    #[arg(long)]
    pub renew: bool,
}

#[derive(Debug, Args)]
pub struct InitArgs {
    /// Skip credential entry for now (interactive TTY will prompt again on next run)
    #[arg(long, visible_alias = "no-init")]
    pub skip: bool,

    /// Re-prompt and overwrite existing encrypted credentials
    #[arg(long)]
    pub force: bool,

    /// Save credentials without running immediate online login verification
    #[arg(long)]
    pub no_login: bool,

    /// Browser kernel provisioning mode: install (default), skip, or none
    #[arg(long, default_value = "install", value_parser = ["install", "skip", "none"])]
    pub browser: String,

    /// Optional custom target directory for Skill deployment
    #[arg(long)]
    pub skill_dir: Option<String>,

    /// SCU account ID when provisioning non-interactively with --password-stdin
    #[arg(long)]
    pub username: Option<String>,

    /// Read password from stdin in non-interactive environments
    #[arg(long)]
    pub password_stdin: bool,

    /// Copy the current binary into <ROOT>/bin and register entry shims & user PATH
    #[arg(long)]
    pub install_self: bool,
}

#[derive(Debug, Args)]
pub struct UpgradeArgs {
    /// Build and upgrade from a local source checkout directory
    #[arg(long, num_args = 0..=1, default_missing_value = "")]
    pub local: Option<String>,

    /// Force re-downloading and replacing the remote binary even if the version matches
    #[arg(long)]
    pub force: bool,

    /// Browser kernel verification mode: install (default) or skip
    #[arg(long, default_value = "install", value_parser = ["install", "skip"])]
    pub browser: String,
}

#[derive(Debug, Args)]
pub struct UninstallArgs {
    /// Non-interactive confirmation flag (accepted for script compatibility)
    #[arg(long)]
    pub yes: bool,
}

#[derive(Debug, Args)]
pub struct CacheArgs {
    /// Operation: status or clean
    #[arg(default_value = "status", value_parser = ["status", "clean"])]
    pub action: String,
}

#[derive(Debug, Args)]
pub struct SkillArgs {
    /// Optional custom target Skill directory
    #[arg(long)]
    pub skill_dir: Option<String>,
}
