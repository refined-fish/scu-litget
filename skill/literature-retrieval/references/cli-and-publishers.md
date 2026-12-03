# CLI Options & SCU Institutional Routing Reference

## 1. `litget` Command Quick Reference

All commands output UTF-8 JSON (`{"ok": true, "data": ...}` or `{"ok": false, "error": {...}}`). Add `--compact` when invoking from an Agent to save tokens.

| Command | Key Flags | Notes |
| :--- | :--- | :--- |
| `litget info <id>` | `--compact` | Resolves DOI, PMID, PMCID, arXiv ID, Elsevier PII, abstract, OA PDF candidates, and SCU WebVPN ACL status. |
| `litget text <id>` | `-o <dir>`, `--outline`, `--sections <csv>`, `--max-chars <N>`, `--force-institution`, `--headed`, `--no-auto-login` | Progressive full-text Markdown. Saves `<slug>.md` in output directory; auto-opens login window if SCU session expired. |
| `litget pdf <id>` | `-o <dir>`, `--force-institution`, `--headed`, `--no-auto-login` | Downloads and validates PDF (`%PDF-` + PyMuPDF page check); auto-opens login window if SCU session expired. |
| `litget assets <id>` | `--probe` / `--download`, `--types figures,supplements`, `--names <csv>`, `-o <dir>`, `--pdf <path>`, `--force-institution`, `--headed`, `--no-auto-login` | Probes/downloads figure masters and supplements; falls back to extracting PDF embedded images if needed. |
| `litget auth <op>` | `login`, `status`, `logout`, `--timeout <sec>`, `--renew` | Manages Edge/Chrome SCU session under `%LOCALAPPDATA%\scu-lit` (or `~/.local/share/scu-lit`). `status` checks live cookies without background auto-renewal unless `--renew` is passed. |
| `litget open <id>` | `--webvpn` / `--carsi` | Opens article in visible persistent browser so user can complete CARSI institution binding or manual downloads. |
| `litget setup` | `--login`, `--claude`, `--codex`, `--skill-dir <dir>` | Installs `literature-retrieval` into user global skill dirs (`~/.agents/skills/`, `~/.gemini/config/skills/`), optionally runs `auth login`, and executes `doctor`. |
| `litget install-skill` | `--claude`, `--codex`, `--skill-dir <dir>` | Installs or refreshes the global `literature-retrieval` skill files only. |
| `litget uninstall-skill` | `--skill-dir <dir>` | Removes installed `literature-retrieval` skill directories from user global dirs. |
| `litget doctor` | `--compact` | Checks `litget` version, browser availability, `uv`/`paper-search`/`npx`, global skills, and SCU auth status. |

## 2. `paper-search` Multidisciplinary Search Reference

- Cross-source search (OpenAlex, Crossref, PubMed, Europe PMC):
  ```bash
  paper-search search "<query>" -s openalex,crossref,pubmed -n 10
  ```
- Preprints + OpenAlex:
  ```bash
  paper-search search "<query>" -s openalex,arxiv,biorxiv,medrxiv -n 10
  ```

## 3. SCU Institutional Access Channels

### SCU WebVPN v2 (`webvpn.scu.edu.cn`)
- URL rewrite formula:
  - `escaped_host = host.lower().replace("-", "--").replace(".", "-")`
  - `https://{scheme}-{escaped_host}-{port}.webvpn.scu.edu.cn{path}{?query}`
- Verified WebVPN-accessible domains (200/302):
  `www.sciencedirect.com`, `www.cell.com`, `link.springer.com`, `www.nature.com`, `onlinelibrary.wiley.com`, `jamanetwork.com`, `academic.oup.com`, `www.tandfonline.com`, `journals.sagepub.com`, `pubs.acs.org`, `pubs.rsc.org`, `ieeexplore.ieee.org`, `kns.cnki.net`, `www.wanfangdata.com.cn`, `lib.scu.edu.cn`.
- Verified WebVPN HTTP 403 domains (automatically routed to CARSI):
  `www.thelancet.com`, `www.science.org`, `www.pnas.org`, `www.nejm.org`, `www.bmj.com`, `journals.lww.com`, `api.elsevier.com`.
- **Elsevier / Lancet / Cell PII Optimization**:
  DOIs under `10.1016/*` resolve their Elsevier PII via Crossref `alternative-id` or `linkinghub.elsevier.com` and automatically route to `www.sciencedirect.com/science/article/pii/{PII}` inside WebVPN.

## 4. Publisher Asset Rules

- **PMC / Europe PMC**: JATS `<fig>` and `<supplementary-material>` converted to Europe PMC `/bin/` URLs; `oa.fcgi` checked if a direct file fails.
- **ScienceDirect**: Figure thumbnails (`grX.jpg` / `grX_sml.jpg`) automatically upgraded to `grX_lrg.jpg`; supplements match `mmc*`.
- **Springer / Nature**: Figure URLs upgraded from `/lw685/` to `/full/`; supplements match `MOESM*`.
- **Wiley**: Prefers `data-lg-src` for high-res figures; supplements match `supinfo`.
