# `litget` command reference

Use one of these identifiers: DOI, PMID, PMCID, arXiv ID, Elsevier PII, or publisher URL.

## Commands

| Command | Options | Result |
| :--- | :--- | :--- |
| `litget info <id>` | `--compact` | Metadata and routing information |
| `litget pdf <id>` | `-o <dir>`, `--headed`, `--no-auto-login`, `--compact` | PDF file |
| `litget text <id>` | `-o <dir>`, `--outline`, `--sections <csv>`, `--max-chars <n>`, `--headed`, `--no-auto-login`, `--compact` | Markdown full text |
| `litget assets <id>` | `--probe` / `--download`, `--types figures,supplements`, `--names <csv>`, `-o <dir>`, `--pdf <path>`, `--headed`, `--no-auto-login`, `--compact` | Figures and supplementary files |

All commands write JSON to stdout. Use `--compact` for one-line output.

If a command reports that login is required, ask the user to run `litget init` once, then run the command again.
