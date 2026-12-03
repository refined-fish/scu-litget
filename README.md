# SCU 学术文献可靠分级获取体系 (`scu-lit` / `litget`)

面向 AI Agent 与本地科研工作流的**分级学术文献获取工具链**：**公开 OA 文献优先直连，付费闭源文献自动降级至四川大学（SCU）机构认证通道（WebVPN / CARSI）**。

全局安装后，任何项目工作区中的 AI Agent 都可直接调用 `litget` CLI 与内置的 `literature-retrieval` 全局 Skill。

---

## 1. 总体架构与安全设计

| 层级 | 工具 | 负责范围 |
| :--- | :--- | :--- |
| **生物医学检索层** | `@cyanheads/pubmed-mcp-server` (MCP) | PubMed 高级检索、MeSH 词表、NIH iCite 引用指标、Europe PMC 预印本、PMC JATS 结构化章节 |
| **跨学科检索层** | `paper-search` CLI (`paper-search-mcp`) | 跨学科广域检索（OpenAlex 2.5 亿+、Crossref、arXiv、bioRxiv、medRxiv、DOAJ、CORE 等公开源） |
| **分级全文与机构层** | `litget` CLI（本仓库 `scu-lit`） | 单篇跨库 ID/摘要聚合、按需章节全文（JATS/arXiv/PDF→MD）、原版 PDF 校验下载、高清原图/补充材料探测与下载、SCU WebVPN/CARSI 登录与降级 |
| **Agent 编排规范** | `literature-retrieval` 全局 Skill | 随包打包并在用户目录全局安装，约束 Agent 执行「先标题摘要 → 再结构化正文 → 再原版 PDF → 最后原图/附件」的 4 级渐进流程 |

### 认证与合规机制（方式 A：失效自动弹窗人工登录）

- **不保存明文密码、不破解验证码、不做后台自动持久化**：
  - 全程复用本机已安装的 Edge 或 Chrome 浏览器，不保存用户学号或密码，绝不内置或调用任何验证码 OCR / 反爬绕过逻辑。
  - `litget auth status` 默认仅轻量校验当前本地浏览器会话是否存活，不配置后台静默续期。
- **Agent 调用失效自动弹窗**：
  - 当 `litget pdf` / `litget text` / `litget assets` 需要走川大机构通道且当前会话未初始化或已失效时，程序会**自动弹出本地可见 Edge/Chrome 登录页面**（`https://webvpn.scu.edu.cn/auth/login`）并阻塞等待用户手动完成统一身份认证（含验证码或扫码），登录成功后立即自动继续完成当前文献下载任务。
  - 支持文件锁串行化多个并发 Agent 请求，避免同时拉起多个登录窗口；也支持通过 `--no-auto-login` 或环境变量 `LITGET_AUTO_LOGIN=0` 在无桌面环境中关闭自动弹窗。
  - 依然完整保留手动登录命令 `litget auth login`、`litget auth status`、`litget auth logout`。
- **WebVPN v2 智能转写与 CARSI 兜底**：
  - 域名转写：`escaped_host = host.lower().replace("-", "--").replace(".", "-")` $\rightarrow$ `https://https-{escaped_host}-443.webvpn.scu.edu.cn/...`
  - **Elsevier / Lancet / Cell (`10.1016/*`) 智能 PII 路由**：自动解析 PII 并重写至 WebVPN 白名单内的 `www.sciencedirect.com/science/article/pii/{PII}`。
  - **CARSI 兜底**：对非 WebVPN 白名单域名（如 `www.science.org`、`www.pnas.org`、`www.nejm.org`、`www.bmj.com`），支持 `litget open <id> --carsi` 在可见浏览器由本人完成机构选择并持久化 Cookie。
- **人机验证拦截**：遇到 Cloudflare Turnstile / CAPTCHA 等出版商反爬验证时立即中止自动化并返回退出码 `3`，提示由本人运行 `--headed` 完成验证。

---

## 2. 新电脑安装与初始化指南

### 前置准备
1. 本机已安装 **Microsoft Edge** 或 **Google Chrome**（用于川大登录与机构通道；无需额外下载 Playwright 浏览器二进制）。
2. 已安装 `uv`（若尚未安装）：
   - **Windows (PowerShell)**：
     ```powershell
     powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
     ```
   - **macOS / Linux**：
     ```bash
     curl -LsSf https://astral.sh/uv/install.sh | sh
     ```
   *(安装完成后请重开终端以刷新环境变量。)*

### 方式一：一键全局安装（推荐）

一条命令完成 `litget`、`paper-search` 安装、用户级全局 Skill 部署与环境自检：

- **Windows PowerShell**：
  ```powershell
  irm https://raw.githubusercontent.com/refined-fish/scu-lit/main/scripts/install.ps1 | iex
  ```
- **macOS / Linux**：
  ```bash
  curl -LsSf https://raw.githubusercontent.com/refined-fish/scu-lit/main/scripts/install.sh | bash
  ```

### 方式二：分步手动安装与自定义初始化

```powershell
# 1. 全局安装 litget CLI（自动包含内置 literature-retrieval Skill）
uv tool install --python 3.12 --force git+https://github.com/refined-fish/scu-lit.git

# 2. 全局安装跨学科检索 CLI（paper-search）
uv tool install --python 3.12 paper-search-mcp

# 3. 刷新 PATH（如提示需要，重开终端）
uv tool update-shell

# 4. 全局安装 Agent 技能到用户目录并运行环境自检
# 默认写入 ~/.agents/skills/literature-retrieval 与 ~/.gemini/config/skills/literature-retrieval
litget setup

# 如同时使用 Claude Code 或 Codex，可追加对应开关：
litget setup --claude --codex

# 如希望在初始化时顺便完成首次川大登录：
litget setup --login
```

安装完成后，运行 `litget doctor` 检查所有组件状态（版本、Edge/Chrome、伴随 CLI、全局 Skill 路径、川大登录态）。

### 可选：配置 PubMed MCP（推荐用于生物医学检索）

若你的 AI Agent 客户端（如 Antigravity / Claude Code）需要直接使用 `pubmed_*` 工具，请确保本机已安装 Node.js（提供 `npx`），并在全局 MCP 配置（如 `~/.gemini/config/mcp_config.json`）中添加：

```json
{
  "mcpServers": {
    "pubmed": {
      "command": "npx",
      "args": ["-y", "@cyanheads/pubmed-mcp-server@latest"],
      "env": {
        "MCP_TRANSPORT_TYPE": "stdio",
        "MCP_LOG_LEVEL": "info"
      }
    }
  }
}
```

### 日常使用与手动认证

- **零额外初始化即可直接检索**：公开 OA 文献（PMC JATS、arXiv、Europe PMC 等）开箱即用，无需登录川大账号。
- **首次或会话过期访问付费闭源文献时**：
  - 直接让 Agent 调用（或自己执行）`litget pdf "<doi>" -o .\downloads` —— 检测到未登录或登录失效时会自动弹出 Edge/Chrome 窗口，你在窗口内点击「本校师生登录」输入学号密码与验证码/扫码后，工具会自动接管后续下载。
  - 若希望提前手动登录，可执行：
    ```powershell
    litget auth login
    litget auth status
    litget auth logout   # 清除本地浏览器缓存与 Cookie
    ```

---

## 3. `litget` 常用命令速查

所有命令默认输出结构化 UTF-8 JSON，配合 `--compact` 可输出单行紧凑 JSON 节省 Agent 上下文：

```powershell
# 1. 元数据、跨库 ID、摘要与通道探测（秒级，不下载大文件）
litget info "10.1038/s41586-020-2649-2" --compact
litget info "32939066" --compact

# 2. 按需获取结构化全文 Markdown（先看大纲，再取指定章节）
litget text "PMC7759461" --outline -o .\downloads --compact
litget text "PMC7759461" --sections "Introduction,Methods" --max-chars 20000 -o .\downloads --compact

# 3. 下载并校验原版 PDF（公开 OA 优先 -> 自动降级川大 WebVPN/CARSI，失效自动弹窗登录）
litget pdf "10.1016/j.phrs.2025.xxxxxx" -o .\downloads --compact
litget pdf "10.1016/j.phrs.2025.xxxxxx" -o .\downloads --headed          # 遇人机验证时人工配合
litget pdf "10.1016/j.phrs.2025.xxxxxx" -o .\downloads --no-auto-login   # 禁止自动弹窗（仅报错退出）

# 4. 探测并按需下载高清原图与补充材料（含 ScienceDirect _lrg 大图与 mmc 附件）
litget assets "PMC7759461" --probe --compact
litget assets "10.1016/j.phrs.2025.xxxxxx" --probe --force-institution --compact
litget assets "PMC7759461" --download --types figures -o .\downloads --compact
litget assets "PMC7759461" --download --types supplements --names "mmc1" -o .\downloads --compact

# 5. 人工打开机构认证浏览器（首次绑定 CARSI 机构或复杂页面排障）
litget open "10.1126/science.xxxxxx" --carsi

# 6. 全局 Skill 与环境管理
litget setup            # 全局安装 Skill 并自检
litget install-skill    # 仅刷新用户目录全局 Skill
litget uninstall-skill  # 卸载用户目录全局 Skill
litget doctor           # 诊断 CLI、浏览器与登录态
```

---

## 4. 升级、卸载与可选环境变量

### 升级与卸载

```powershell
# 升级到最新版本并刷新全局 Skill
uv tool upgrade scu-lit
litget install-skill

# 完全卸载 CLI 与全局 Skill
litget uninstall-skill
uv tool uninstall scu-lit
```

### 可选环境变量配置（`.env`）

参考 [`.env.example`](.env.example)：

- `LITGET_AUTO_LOGIN`：是否允许在 SCU 会话失效时自动弹出浏览器窗口等待人工登录（默认 `1`，设为 `0` 可禁用）。
- `UNPAYWALL_EMAIL`：可选，填入本人邮箱后可额外开启 Unpaywall OA 链接查询。
- `OPENALEX_API_KEY` / `NCBI_API_KEY`：可选，提升高并发查询速率上限。
- `LITGET_DATA_DIR`：可选，覆盖默认会话存储目录（Windows 默认 `%LOCALAPPDATA%\scu-lit`，macOS/Linux 默认 `~/.local/share/scu-lit`）。

---

## 5. 本地开发与测试

```powershell
git clone https://github.com/refined-fish/scu-lit.git
cd scu-lit

# 运行单元测试
uv run --python 3.12 pytest -v

# 本地可编辑模式安装 CLI
uv tool install --python 3.12 --editable . --force
```

项目结构：
- `src/scu_lit/identifiers.py`：DOI / PMID / PMCID / arXiv / Elsevier PII / URL 归一化。
- `src/scu_lit/resolver.py`：OpenAlex + Europe PMC + NCBI IDConv + Crossref + 可选 Unpaywall 聚合与 `10.1016` PII 提取。
- `src/scu_lit/webvpn.py`：SCU WebVPN v2 子域转写与动态 403 白名单探测缓存。
- `src/scu_lit/fulltext_oa.py` & `pdf_oa.py`：Tier 1 结构化 JATS/arXiv 正文与 `%PDF-`/PyMuPDF 校验下载。
- `src/scu_lit/browser_auth.py` & `institutional.py` & `assets.py`：Tier 2 Edge/Chrome 认证、失效自动弹窗重试、WebVPN/CARSI 下载、合规反爬拦截及高清图表提取。
- `src/scu_lit/setup_env.py`：内置 Skill 查找、用户级全局 Skill 安装/卸载与 `doctor` 自检。
- `skill/literature-retrieval/`：内置分发并随 wheel 打包的 Agent Skill。
- `scripts/install.ps1` & `scripts/install.sh`：新电脑一键安装脚本。
