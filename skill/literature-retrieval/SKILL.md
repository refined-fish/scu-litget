---
name: literature-retrieval
description: >-
  Use when searching academic literature (biomedical via PubMed/Europe PMC or
  cross-disciplinary via OpenAlex/Crossref/arXiv), resolving article metadata
  and abstracts, retrieving full-text Markdown or PDFs with tiered fallback
  (open-access first, then Sichuan University WebVPN/CARSI institutional login),
  or probing and downloading high-resolution figures and supplementary materials.
---

# Academic Literature Tiered Retrieval (`literature-retrieval`)

Follow a **progressive, on-demand retrieval** workflow. Do NOT fetch full texts, PDFs, or all figures up front when the user only needs screening or abstracts.

## Tool Roles

| Layer | Tool | When to Use |
| :--- | :--- | :--- |
| **Biomedical Discovery & MeSH** | `pubmed_*` MCP tools (`pubmed_search_articles`, `pubmed_fetch_articles`, `pubmed_europepmc_search`, `pubmed_lookup_mesh`, `pubmed_fetch_citation_metrics`) | First choice for biomedical/clinical/dental topics, MeSH grounding, preprints, and NIH iCite metrics. |
| **Multidisciplinary Discovery** | `paper-search` CLI (`paper-search search "<query>" -s openalex,crossref,pubmed -n 10`) | Broad cross-disciplinary search (OpenAlex, Crossref, arXiv, bioRxiv, medRxiv, Semantic Scholar, DOAJ, CORE, etc.). |
| **Tiered Full-Text, PDF, Assets & SCU Access** | `litget` CLI (`info`, `text`, `pdf`, `assets`, `auth`, `open`, `setup`, `doctor`) | Single-article resolution, OA-first retrieval, SCU WebVPN/CARSI fallback for paywalled articles, high-res figures/supplements, and global skill setup. |

## 4-Stage Progressive Workflow

### Stage 1: Discovery & Screening (Metadata & Abstracts Only)
1. Search with `pubmed_search_articles` (biomedical) or `paper-search search "<query>" -s openalex,crossref,pubmed -n 10` (broad/interdisciplinary).
2. For specific DOIs, PMIDs, PMCIDs, arXiv IDs, or publisher URLs, run:
   ```bash
   litget info "<id>" --compact
   ```
   Check `metadata` (title, abstract, cross-IDs, `is_oa`) and `access_plan` (`recommended_tier`, `scu_channel`).

### Stage 2: Structured Full Text on Demand
1. First inspect the section outline before dumping large text into context:
   ```bash
   litget text "<id>" --outline -o "<workspace_dir>" --compact
   ```
2. Then request only the needed sections or a bounded excerpt:
   ```bash
   litget text "<id>" --sections "Methods,Results" --max-chars 25000 -o "<workspace_dir>" --compact
   ```
   - `litget text` automatically prefers **PMC / Europe PMC JATS XML** (with Markdown tables) → **arXiv HTML** → **OA PDF Markdown** (`pymupdf4llm`) → **SCU institutional HTML / PDF**.

### Stage 3: Original PDF Archiving (OA First → SCU Institutional Fallback)
When the original PDF is needed (archiving, reading figures/layout via `read_file`, or non-XML articles):
```bash
litget pdf "<id>" -o "<workspace_dir>" --compact
```
- Tier 1 downloads OA PDFs directly and validates `%PDF-` + page count via PyMuPDF.
- Tier 2 automatically falls back to SCU WebVPN (`*.webvpn.scu.edu.cn`, including `10.1016/*` Elsevier/Lancet/Cell PII rerouting to ScienceDirect) or CARSI.

### Stage 4: High-Resolution Figures & Supplementary Materials
1. Always probe the manifest first (zero heavy downloads):
   ```bash
   litget assets "<id>" --probe -o "<workspace_dir>" --compact
   ```
   *(Add `--force-institution` if the article is paywalled and figures come from publisher HTML.)*
2. Download only the required assets:
   ```bash
   litget assets "<id>" --download --types figures -o "<workspace_dir>" --compact
   litget assets "<id>" --download --types supplements --names "mmc1,MOESM" -o "<workspace_dir>" --compact
   ```

## Handling SCU Authentication & Human Verification Gates

### On-Demand Interactive Browser Login (Default)
- `litget` never stores plaintext passwords, never uses OCR/auto-bypass for CAPTCHAs, and does not run background auto-persistence.
- When `litget pdf`, `litget text`, or `litget assets` requires SCU institutional access and the local session is missing or expired, `litget` **automatically launches a visible local Edge/Chrome login window** (`https://webvpn.scu.edu.cn/auth/login`) and waits for the user to complete SCU unified login manually, then resumes the retrieval command automatically.
- **Agent execution guidance**: When running `litget` on paywalled papers, allow sufficient command timeout (180–300s) and remind the user to complete login in the popped-up browser window if prompted on `stderr`. Only pass `--no-auto-login` in strictly non-interactive/headless environments.
- Manual session management commands remain available: `litget auth login`, `litget auth status --compact`, `litget auth logout`.

### Error Handling (`error.kind`)
Inspect `error.kind` when `litget` exits non-zero:

- **`scu_auth_required` (exit code 2)**:
  Occurs if the user closed the auto-popped login window before completing authentication, timed out, or ran with `--no-auto-login` / `LITGET_AUTO_LOGIN=0`. Re-run the command (without `--no-auto-login`) or ask the user to run:
  ```bash
  litget auth login
  ```

- **`human_verification_required` (exit code 3)**:
  **NEVER** attempt to bypass, click, OCR, or script around a CAPTCHA, Turnstile, or anti-bot gate. Immediately stop automated retries and instruct the user to run the headed command so they can complete verification in person:
  ```bash
  litget pdf "<id>" --headed -o "<workspace_dir>"
  # or for first-time CARSI institution selection:
  litget open "<id>" --carsi
  ```

For full CLI flags, setup/doctor commands, publisher-specific notes, and WebVPN whitelist details, read [cli-and-publishers.md](./references/cli-and-publishers.md).
