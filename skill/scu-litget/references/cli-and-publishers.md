# `scu-litget` Command Reference

Supported target identifiers: DOI, PMID, PMCID, Elsevier PII, or publisher article URL.

## Commands

| Command | Options | Output |
| :--- | :--- | :--- |
| `scu-litget info <id>` | `--compact` | Publisher metadata and SCU routing plan (`webvpn` / `carsi`) |
| `scu-litget pdf <id>` | `-o <dir>`, `--headed`, `--no-auto-login`, `--compact` | Validated publisher PDF |
| `scu-litget text <id>` | `-o <dir>`, `--outline`, `--sections <csv>`, `--max-chars <n>`, `--headed`, `--no-auto-login`, `--compact` | Structured Markdown full text |
| `scu-litget assets <id>` | `--probe` / `--download`, `--types figures,supplements`, `--names <csv>`, `-o <dir>`, `--pdf <path>`, `--headed`, `--no-auto-login`, `--compact` | High-resolution figures and supplementary files |

All commands output UTF-8 JSON to stdout. Pass `--compact` for single-line JSON.

If authentication is not yet initialized, ask the user to run `scu-litget init` once in their terminal and then retry.
