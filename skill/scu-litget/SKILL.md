---
name: scu-litget
description: >-
  Retrieve non-public academic articles (PDF, structured Markdown full text, high-resolution figures,
  and supplementary materials) through Sichuan University institutional access (`scu-litget` CLI) when
  you already have a reliable target identifier (DOI, PMID, PMCID, Elsevier PII, or publisher article URL).
  Do not use for keyword search, literature discovery, or open preprints such as arXiv.
---

# SCU Institutional Literature Retrieval (`scu-litget`)

Use `scu-litget` only when you already have a reliable target publisher article identifier (DOI, PMID, PMCID, Elsevier PII, or publisher article URL) and need to retrieve content behind Sichuan University institutional access. `scu-litget` does not perform keyword search, literature discovery, or open preprint (e.g. arXiv) retrieval.

## Commands

```bash
scu-litget info "<id>" --compact
scu-litget pdf "<id>" -o "<output_dir>" --compact
scu-litget text "<id>" --outline -o "<output_dir>" --compact
scu-litget text "<id>" --sections "Methods,Results" --max-chars 25000 -o "<output_dir>" --compact
scu-litget assets "<id>" --probe -o "<output_dir>" --compact
scu-litget assets "<id>" --download --types figures,supplements -o "<output_dir>" --compact
scu-litget assets "<id>" --download --types figures --names "Figure 1,Fig. 2" -o "<output_dir>" --compact
```

## Operational Rules

- Pass `--compact` for single-line UTF-8 JSON output.
- **Do not run concurrently**: `pdf`, `text`, `assets`, and `open` share a single persistent browser session lock. Always run them sequentially (wait for one command to finish before starting the next).
- If `scu-litget` reports `scu_auth_required`, ask the user to run `scu-litget init` (or `scu-litget auth login`) once in an interactive terminal, then retry.
- If `scu-litget` reports `human_verification_required` on a desktop machine, ask the user to run the command with `--headed` once.
- If a CARSI-routed article (`access_plan.scu_channel == "carsi"`) fails because first-time institutional sign-in is needed, ask the user on a desktop machine to run `scu-litget open "<id>" --carsi` once to bind Sichuan University access, then retry.
