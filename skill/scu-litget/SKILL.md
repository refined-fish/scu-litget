---
name: scu-litget
description: >-
  Retrieve subscription-gated academic literature via Sichuan University institutional access
  (`scu-litget` CLI) in three progressive layers: L1 metadata & routing card, L2 cached Markdown
  outline & line/section slices, and L3 figure/supplement/PDF handle manifests & exports. Use ONLY
  for restricted non-open-access articles given a concrete URL, DOI, PMID, PMCID, or PII; do NOT
  call for literature search/discovery or known open-access (OA) papers.
---

# SCU Institutional Literature Retrieval (`scu-litget`)

## Scope & Boundaries

- **Target use case**: Subscription-restricted publisher articles accessible through Sichuan University institutional channels (`WebVPN` / `CARSI`), given an exact article URL, DOI, PMID, PMCID, or Elsevier PII.
- **Do NOT use for**: Keyword search, topic discovery, or **known Open Access (OA) articles** (use lightweight public tools for OA papers instead).

## Three-Layer Progressive Workflow

Always start at the lightest layer needed. Metadata, full-text Markdown, and asset handle manifests are cached automatically; pass `--refresh` only when forcing a re-fetch.

```bash
# L1 — Metadata, abstract, resource overview, and SCU channel routing card
scu-litget info "<id_or_url>" --compact

# L2 — Full-text Markdown cache: inspect section outline + 1-based line ranges first, then slice
scu-litget text "<id_or_url>" --compact
scu-litget text "<id_or_url>" --lines 120:260 --compact
scu-litget text "<id_or_url>" --sections "Methods,Discussion" --max-chars 25000 --compact

# L3 — Asset handles & safe export: probe stable handles first, then export selected items to -o <dir>
scu-litget assets "<id_or_url>" --compact
scu-litget assets "<id_or_url>" --download --ids "fig-1,supp-1" -o "<output_dir>" --compact
scu-litget pdf "<id_or_url>" -o "<output_dir>" --compact
```

## Response Envelope & Operational Rules

- Every command prints pure UTF-8 JSON to `stdout`:
  - Success (`exit 0`): `{"ok": true, "data": {...}, "meta": {"next_commands": [...]}}`
  - Error (`exit 1..6`): `{"ok": false, "error": {"kind": "...", "message": "...", "hint": "...", "details": {...}}}`
- **Sequential execution**: Browser-backed commands (`text` on cache miss, `assets`, `pdf`, `open`) share a single session lock. Run them one at a time, never in parallel.
- Pass `--full` to `scu-litget text` only when the entire article body is explicitly required; if `--sections` returns `section_count == 0`, inspect `render.available_sections` or slice with `--lines`.
- If `error.kind` is `init_required` or `scu_auth_required` (`exit 2`), ask the user to run `scu-litget init` (or `scu-litget auth login`) once in an interactive terminal, then retry.
- If `error.kind` is `human_verification_required` (`exit 3`), ask the user on a desktop machine to run the command with `--headed` in an interactive terminal once, then retry.
- If `error.kind` is `environment_unavailable` (`exit 4`), run `scu-litget doctor --compact` to inspect missing prerequisites or ask the user to run `scu-litget init`.
