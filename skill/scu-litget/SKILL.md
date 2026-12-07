---
name: scu-litget
description: >-
  Retrieve subscription-gated academic literature via Sichuan University institutional access
  (`scu-litget` CLI) in three progressive layers: L1 metadata & routing card, L2 cached Markdown
  outline, slices, or full text, and L3 figure/supplement/PDF handle manifests & exports. Use ONLY
  for restricted non-open-access articles given a concrete URL, DOI, PMID, PMCID, or PII; do NOT
  call for literature search/discovery or known open-access (OA) papers.
---

# SCU Institutional Literature Retrieval (`scu-litget`)

## 1. Tool Positioning & Scope Boundaries

- **Purpose**: Retrieve metadata, structured full-text Markdown, publisher PDFs, high-resolution figures, and supplementary materials for subscription-restricted academic papers through Sichuan University institutional channels (`WebVPN` / `CARSI`).
- **Required Input**: A concrete article landing URL, DOI (e.g. `10.1038/s41586-024-07487-w`), PMID, PMCID, or Elsevier PII.
- **Strict Exclusions**:
  - Do **NOT** use for keyword search, literature discovery, or citation exploration.
  - Do **NOT** call when target content is already accessible via standard web fetch or public literature tools (**known Open Access (OA) articles**) — institutional browser sessions have higher latency; invoke `scu-litget` only when institutional subscription access is required (or check `scu-litget info "<id>" --compact` -> `resources_overview.is_open_access` if uncertain).

---

## 2. Three-Layer Progressive Commands & Full Parameter Reference

Global flag available on every subcommand:
- `--compact`: Print single-line UTF-8 JSON to `stdout` (recommended for all Agent calls).

### Layer 1 (`L1`): Metadata, Resource Overview & Routing Card — `scu-litget info`

```bash
scu-litget info "<id_or_url>" [--refresh] --compact
```

| Argument / Flag | Description |
| :--- | :--- |
| `<id_or_url>` | Target article URL, DOI, PMID, PMCID, or Elsevier PII. |
| `--refresh` (alias `--no-cache`) | Ignore cached L1 metadata and re-query upstream metadata endpoints. |

### Layer 2 (`L2`): Cached Full-Text Markdown & Slicing — `scu-litget text`

Converts and caches the article full text locally. By default (when `--lines`, `--sections`, and `--full` are omitted), returns the hierarchical section outline with 1-based line ranges.

```bash
# 1. Inspect section outline + 1-based line intervals first (default)
scu-litget text "<id_or_url>" --compact

# 2. Slice by 1-based inclusive line range or by section title subtree
scu-litget text "<id_or_url>" --lines 120:260 --compact
scu-litget text "<id_or_url>" --sections "Methods,Discussion" --max-chars 25000 --compact

# 3. Retrieve the entire full-text Markdown body inline (optionally export .md to -o <dir>)
scu-litget text "<id_or_url>" --full [-o "<output_dir>"] --compact
```

| Argument / Flag | Description |
| :--- | :--- |
| `<id_or_url>` | Target article URL, DOI, PMID, PMCID, or Elsevier PII. |
| `--outline` | Return section headings, nesting levels, character counts, and 1-based line ranges (default when no slice/full flag is passed; mutually exclusive with `--lines` and `--full`). |
| `--lines <RANGE>` | 1-based inclusive line slice from cached Markdown (`START:END`, `START-END`, `START:`, `:END`, or single line `N`; mutually exclusive with `--sections`, `--outline`, and `--full`). |
| `--sections <LIST>` | Comma-separated section title substrings (case-insensitive, merges matching section subtrees, e.g. `"Results,Methods"`; mutually exclusive with `--lines` and `--full`). |
| `--full` | Return the entire cached Markdown document inline in `data.content` (mutually exclusive with `--outline`, `--lines`, and `--sections`). |
| `--max-chars <N>` | Cap returned `data.content` length to at most `N` characters (`data.render.truncated` becomes `true` if truncated). |
| `-o, --output <DIR>` | Optional directory to also write the exported `<canonical_slug>.md` file safely. |
| `--refresh` (alias `--no-cache`) | Ignore local L2 Markdown cache and re-fetch from the publisher page. |
| `--headed` | Launch a visible desktop browser window when manual verification is required by the publisher. |
| `--no-auto-login` | Disable automatic credential login (only attempt lossless SSO session renewal). |

### Layer 3 (`L3`): Asset Handle Manifest & Safe Export — `scu-litget assets` / `scu-litget pdf`

Caches only the lightweight handle manifest (`pdf-main`, `fig-1`, `ext-fig-1`, `supp-1`, etc.), never heavy binary files. Export selected handles (or `--all`) into `-o <output_dir>`.

```bash
# 1. Probe available PDF, high-res figure, and supplement handles (default)
scu-litget assets "<id_or_url>" --compact

# 2. Export specific handles, categories, or names into <output_dir>
scu-litget assets "<id_or_url>" --download --ids "fig-1,supp-1" -o "<output_dir>" --compact
scu-litget assets "<id_or_url>" --download --types figures,supplements -o "<output_dir>" --compact
scu-litget assets "<id_or_url>" --download --names "Figure 1,Extended Data Fig. 1" -o "<output_dir>" --compact

# 3. Export ALL probed assets (PDF + all figures + all supplements) into <output_dir>
scu-litget assets "<id_or_url>" --download --all -o "<output_dir>" --compact

# 4. Direct shortcut to export only the validated publisher PDF
scu-litget pdf "<id_or_url>" -o "<output_dir>" --compact
```

**`scu-litget assets` flags:**

| Argument / Flag | Description |
| :--- | :--- |
| `<id_or_url>` | Target article URL, DOI, PMID, PMCID, or Elsevier PII. |
| `--probe` | Probe and return the handle manifest without downloading files (default when `--download` and `--all` are omitted; conflicts with `--download` and `--all`). |
| `--download` | Download matching assets into `-o <output_dir>` (requires `--ids`, `--types`, `--names`, or `--all`). |
| `--all` | Export every probed asset (`pdf`, `figures`, and `supplements`) into `-o <output_dir>` (implies download mode; cannot be combined with `--ids`, `--types`, or `--names`). |
| `--ids <LIST>` (alias `--id`) | Comma-separated stable handle IDs or filenames from the manifest (e.g. `"fig-1,ext-fig-2,supp-1,pdf-main"`). |
| `--types <LIST>` | Comma-separated asset categories to filter: `pdf`, `figures`, `supplements`, `tables`. |
| `--names <LIST>` | Comma-separated label or filename filters with number-boundary safety (`"Figure 1"` will not match `"Figure 11"` or `"Extended Data Fig. 1"`). |
| `-o, --output <DIR>` | Target export directory (defaults to `./downloads`). |
| `--refresh` (alias `--no-cache`) | Ignore cached L3 handle manifest and re-probe the article page. |
| `--headed` | Launch a visible desktop browser window on desktop systems. |
| `--no-auto-login` | Disable automatic credential login. |

**`scu-litget pdf` flags:**

| Argument / Flag | Description |
| :--- | :--- |
| `<id_or_url>` | Target article URL, DOI, PMID, PMCID, or Elsevier PII. |
| `-o, --output <DIR>` | Target export directory for `<canonical_slug>.pdf` (defaults to `./downloads`). |
| `--refresh` (alias `--no-cache`) | Re-download even if a validated PDF already exists at the target path. |
| `--headed` | Launch a visible desktop browser window on desktop systems. |
| `--no-auto-login` | Disable automatic credential login. |

### Diagnostics & Cache Inspection (Non-Interactive Safe)

```bash
scu-litget doctor --compact                 # Inspect environment, browser engine, auth, and cache health
scu-litget auth status [--renew] --compact  # Check SCU session status (--renew attempts lossless SSO renewal)
scu-litget cache [status|clean] --compact   # Inspect cache usage or clear cached metadata/fulltext
```

---

## 3. JSON Response Structure & Exit Codes

All commands write pure UTF-8 JSON to `stdout` (logs/prompts go only to `stderr`):

- **Success (`exit 0`)**:
  ```json
  {
    "ok": true,
    "data": { "...": "layer-specific payload" },
    "meta": { "next_commands": ["..."] }
  }
  ```
  - **L1 (`info`) `data`**: `canonical_slug`, `cached`, `parsed`, `metadata` (`title`, `authors`, `journal`, `year`, `doi`, `pmid`, `pmcid`, `pii`, `is_open_access`, `oa_status`, `oa_url`, `abstract`, `landing_url`, `publisher_domain`), `resources_overview` (`has_abstract`, `is_open_access`, `oa_status`, `oa_url`, `scu_channel`, `l2_fulltext_cached`, `l3_handles_cached`), `access_plan`.
  - **L2 (`text`) `data`**: `canonical_slug`, `tier`, `source`, `exported_markdown_path`, `content`, `render` (`outline`, `total_lines`, `total_chars`, `section_count`, `sections` or `start_line`/`end_line`/`has_more`, `truncated`, `available_sections`), `metadata`.
  - **L3 (`assets`) `data`**:
    - `mode == "probe"`: `canonical_slug`, `cached`, `total`, `pdf`, `figures`, `supplements`, `other` (each item has `id`, `kind`, `name`, `label`, `caption`, `url`), `metadata`.
    - `mode == "download"`: `canonical_slug`, `output_dir`, `requested_count`, `downloaded` (each item includes `local_path`, `size_bytes`, `mime_type`), `failed`, `metadata`.
  - **L3 (`pdf`) `data`**: `pdf_path`, `url`, `page_count`, `size_bytes`, `source`, `canonical_slug`, `access_plan`, `metadata`.

- **Error (`exit 1..6`)**:
  ```json
  {
    "ok": false,
    "error": { "kind": "...", "message": "...", "hint": "...", "details": {} }
  }
  ```

| Exit Code | `error.kind` | Agent Action |
| :--- | :--- | :--- |
| `1` | `input` | Fix malformed identifier, conflicting flags, or invalid output path. |
| `2` | `init_required` / `scu_auth_required` | Ask the user to run `scu-litget init` or `scu-litget auth login` once in an interactive terminal, then retry. |
| `3` | `human_verification_required` | If the tool launched a visible window, ask the user to complete the verification there and retry; if `reason=gui_unavailable`, ask the user to run the command once with `--headed` on a desktop machine, then retry. |
| `4` | `browser_busy` / `environment_unavailable` | If `browser_busy`, wait for the active command to finish and run sequentially; if `environment_unavailable`, run `scu-litget doctor --compact` or ask the user to run `scu-litget init`. |
| `5` | `service` | Inspect `error.details` (`url`, `stage`, `http_status`); if first-time CARSI sign-in is needed, ask the user on a desktop machine to run `scu-litget open "<id>" --carsi` once. |
| `6` | `config` | Ask the user to inspect `<ROOT>/config.json` syntax or permissions. |

## 4. Operational Rules for Agents

1. **Institutional-access fallback only**: First attempt to retrieve literature or facts via existing public tools or direct web queries. Invoke `scu-litget` only when public access is insufficient (subscription-gated full text, embargoed articles, publisher-only PDFs, high-res figures, or restricted supplementary files).
2. **Start shallow**: Run `info` (L1) first if title/abstract or OA routing check suffices; run `text` (L2 outline) before slicing `--lines` or `--sections`; use `--full` only when the entire article text is required.
3. **Never run browser commands in parallel**: `text` (on cache miss), `assets`, `pdf`, and `open` acquire a single session mutex. Always wait for one command to exit before invoking the next.
4. **Fallback on section name mismatch**: If `text --sections` returns `section_count == 0`, read `data.render.available_sections` and slice using `--lines`.
5. **Transparent channel fallback**: When WebVPN is blocked, `text`, `assets`, and `pdf` may retry CARSI automatically; do not ask the user to re-run with `--carsi` unless the error indicates CARSI binding or `gui_unavailable` is required.
