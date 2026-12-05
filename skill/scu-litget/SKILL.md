---
name: scu-litget
description: Retrieve non-public academic articles (PDF, full text, high-resolution figures, and supplementary materials) through Sichuan University institutional access (`scu-litget` CLI).
---

# SCU Institutional Literature Retrieval (`scu-litget`)

Use `scu-litget` when you already have a target publisher article identifier (DOI, PMID, PMCID, Elsevier PII, or publisher article URL) and need to retrieve content that requires Sichuan University institutional access. `scu-litget` does not perform keyword search or open preprint discovery.

## Commands

```bash
scu-litget info "<id>" --compact
scu-litget pdf "<id>" -o "<output_dir>" --compact
scu-litget text "<id>" --outline -o "<output_dir>" --compact
scu-litget text "<id>" --sections "Methods,Results" --max-chars 25000 -o "<output_dir>" --compact
scu-litget assets "<id>" --probe --compact
scu-litget assets "<id>" --download --types figures,supplements -o "<output_dir>" --compact
```

Use `--compact` for single-line JSON output.

- If `scu-litget` reports `scu_auth_required`, ask the user to run `scu-litget init` (or `scu-litget auth login`) once in an interactive terminal, then retry.
- If `scu-litget` reports `human_verification_required` on a desktop machine, ask the user to run the command with `--headed` once.
