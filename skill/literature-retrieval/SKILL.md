---
name: literature-retrieval
description: Retrieve a known article's PDF, full text, figures, or supplementary materials through Sichuan University access with the `litget` CLI.
---

# Literature retrieval

Use `litget` when the user already has an article identifier: DOI, PMID, PMCID, arXiv ID, Elsevier PII, or publisher URL.

## Commands

```bash
litget pdf "<id>" -o "<output_dir>" --compact
litget text "<id>" -o "<output_dir>" --compact
litget text "<id>" --sections "Methods,Results" --max-chars 25000 -o "<output_dir>" --compact
litget assets "<id>" --download --types figures -o "<output_dir>" --compact
litget info "<id>" --compact
```

Use `--compact` for one-line JSON.

If `litget` reports that login is required, ask the user to run `litget init` once, then retry the command.
