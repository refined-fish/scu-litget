use std::io::{self, Write};

#[tokio::main]
async fn main() {
    let Some((envelope, exit_code, compact)) = scu_litget::dispatch_cli(std::env::args_os()).await
    else {
        return;
    };

    let serialized = if compact {
        serde_json::to_string(&envelope)
    } else {
        serde_json::to_string_pretty(&envelope)
    }
    .unwrap_or_else(|_| r#"{"ok":false,"error":{"kind":"service","message":"JSON serialization error"}}"#.to_string());

    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{serialized}");
    let _ = out.flush();

    std::process::exit(exit_code);
}
