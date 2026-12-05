# 从 v0.3 迁移到目标架构

- 性质：开发执行记录，不是规范
- 状态：**已执行**（2026-12-05；v0.3 → v0.4）
- 目标架构：`docs/ARCHITECTURE.md`
- 原则：`docs/PRINCIPLES.local.md`

## 1. 版本锁定

- `pyproject.toml`：
  - `playwright==1.62.0`
  - `cloakbrowser==0.6.5`
  - `ddddocr==1.6.1`（主依赖，不再用 extra）
- 0.6.5 + Playwright 1.65 会因 `playwright._impl._js_handle` 导入失败；不要升 1.65。
- 更新锁文件并跑完整回归。

## 2. 移除公开全文路径

- `src/scu_lit/fulltext_oa.py`：删除（PMC JATS / arXiv HTML）。
- `src/scu_lit/pdf.py`：保留 `validate_pdf_*`、`extract_markdown_from_pdf`；删除 OA 下载入口。
- `src/scu_lit/cli.py`：删除 Tier 1 OA 分支；`info` 只输出元数据/SCU 路由。
- `src/scu_lit/metadata.py`：保留 Crossref/OpenAlex/Europe PMC 元数据；删除 OA 全文计划、OA PDF URL 逻辑。
- 测试：删除 OA 相关用例；保留 PDF 校验/Markdown 用例。

## 3. 移除 FlareSolverr

- 删除 `src/scu_lit/challenge_solver.py`。
- 删除 `LITGET_FLARESOLVERR_URL` / `LITGET_FLARESOLVERR_TIMEOUT` / `flaresolverr_*` 配置。
- `institutional.ensure_no_gate_browser`：只保留挑战等待 + headed 人工兜底。
- README/Skill/评估文档中的 FlareSolverr 说明删除或移入 `docs/dev/`。

## 4. 浏览器收敛

- `browser_auth.py`：只保留 CloakBrowser 0.6.5 路径；删除标准 Playwright 浏览器、CDP、0.7+ 参数。
- 设置 `CLOAKBROWSER_CACHE_DIR` 到私有数据目录。
- `environment.py`：删除系统 Edge/Chrome/Playwright 浏览器检测；保留平台/系统库检查。
- `setup_env.py`：`setup_cloakbrowser` 改为安装/检查 CloakBrowser 内核。
- 安装清单记录内核版本/校验和。

## 5. 配置与凭据

- 删除 keyring 依赖与 `credentials.py` 的 keyring 逻辑。
- 新增 `config.json` 读写：
  - 用户配置目录；
  - 0600/ACL；
  - 原子写入；
  - 脱敏。
- `onboarding.py`：写配置而不是 keyring。
- `auth.py` / `cli.py`：`auth save` / `logout --forget` 改为写/清配置。
- `auth status`/`doctor`：显示配置路径与 `has_password`，不显示密码。
- 旧版 keyring 中的凭据**不会自动迁移**：升级后运行 `litget init --force` 重新录入一次，旧 keyring 条目可由用户自行清理。

## 6. 安装/更新/卸载

- `scripts/install.ps1|sh`：
  - 删除 `paper-search` 安装；
  - 安装 uv/Python/SCU-Lit/Playwright/CloakBrowser/OCR/Skill；
  - `python -m cloakbrowser install` 到私有缓存；
  - 进入 `litget init`。
- `scripts/update.ps1|sh`：
  - `uv tool install --force`；
  - 按清单更新 CloakBrowser 内核；
  - 不跨 0.6.5。
- 新增 `scripts/uninstall.ps1|sh` / `litget uninstall`：
  - 默认删程序、标记 Skill、私有内核；
  - 保留配置/凭据/会话；
  - `--purge` 显式删配置/凭据/会话。
- 永不默认删除系统 Chrome/Edge、uv、ms-playwright、工作区文件。

## 7. Skill/文档

- `skill/literature-retrieval/SKILL.md`：只保留 `litget` 用法、输入契约、认证/OCR、错误码、降级。
- `references/cli-and-publishers.md`：同上；删除 OA/公开检索/FlareSolverr。
- README：简要介绍 + 使用方法；不写未实现能力。
- `docs/browser-engine.md`、`docs/auth-design.md`、`docs/ARCHITECTURE.md` 同步。
- 历史文档移入 `docs/dev/`。

## 8. 回归清单

- Windows 10/11 x64、Linux x64 干净安装。
- 首次配置可跳过，再启动提醒。
- 冷启动无会话 → OCR 登录（或人工回退）。
- CloakBrowser 0.6.5 启动；至少一个 Cloudflare 出版商 PDF 下载。
- 配置文件权限/脱敏检查。
- 更新清旧依赖；卸载默认保留配置；`--purge` 清理。
- 全量测试通过。

## 9. 执行结果（2026-12-05）

- 依赖锁定为 `playwright==1.62.0`、`cloakbrowser==0.6.5`、`ddddocr==1.6.1`；`uv lock` 通过。
- CloakBrowser 0.6.5 内核已下载到私有缓存（Windows x64，verified checksum），实际启动并加载页面成功。
- `litget info` 对 DOI 完成 OpenAlex/Europe PMC/NCBI/Crossref 元数据解析，输出无 OA 字段。
- 无凭据 `litget pdf` 返回 `scu_auth_required`（退出码 2），没有 OA fallback。
- 配置写入、Windows 当前用户 ACL、`init --skip`、`setup`、`doctor`、`uninstall` 默认保留配置均已验证。
- 独立 uv tool 从 wheel 安装并在隔离环境运行 `litget --version` / `doctor` 成功。
- 测试：`57 passed`；`ruff check --select F` 通过；sdist 不含本地原则文件，wheel 含 Skill。
