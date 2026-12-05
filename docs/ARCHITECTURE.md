# scu-lit 架构文档

- 状态：**目标架构 v1**（2026-12-05；代码已迁移）
- 适用范围：`scu-lit` / `litget` 的安装、配置、认证、SCU 机构通道抓取、Skill 与后续维护
- 优先级：**`docs/PRINCIPLES.local.md` > 本文件 > README / Skill / 代码注释**
- 本文件描述目标状态；当前代码已按此迁移，历史差异与执行记录在 `docs/dev/`。后续开发以本文件为准。

---

## 1. 定位与输入契约

`scu-lit` 只做一件事：**获取用户有权访问的已确定文献内容**；出版商通道使用四川大学 WebVPN/CARSI，arXiv 标识符使用 arXiv 规范页面/PDF。

它不负责“发现文献”，也不判断 OA/非 OA。调用方（用户或 Agent）先自行决定要哪篇文献，然后把请求交给 `litget`：

- DOI：`10.1016/j.phrs.2025.xxxxxx`
- PMID / PMCID
- arXiv ID（唯一不使用 SCU 登录的输入类型，走 arXiv 规范记录）
- Elsevier PII
- 出版商文章 URL

`litget` 的职责是：解析元数据 → 选择通道 → 确保所需登录 → 打开页面 → 获取 PDF / 正文 / 图表 / 补充材料。

调用方负责文献发现与检索；`litget` 从已确定的标识符或 URL 开始工作。

---

## 2. 组件与职责

| 组件 | 性质 | 职责 | 安装位置 |
| :--- | :--- | :--- | :--- |
| **Skill** | 文档 | 告诉 Agent 何时、如何调用 `litget`；不执行代码 | 用户级 Skill 目录 |
| **scu-lit** | Python CLI | 唯一业务主体：配置、登录、路由、抓取、PDF/正文/图表、错误输出 | uv tool 隔离环境 |
| **Playwright** | Python 依赖 | 浏览器 API/协议层；驱动 CloakBrowser；下载/上下文/Storage State | 与 scu-lit 同环境 |
| **CloakBrowser 0.6.5** | 第三方 Chromium 内核 + wrapper | 反检测浏览器；过 Cloudflare/人机挑战；执行页面操作 | wrapper 在 uv 环境；内核在私有缓存 |
| **OCR** | Python 依赖 | 识别 SCU IDaaS 图形验证码 | 与 scu-lit 同环境 |

说明：

- Skill 不是运行时组件，不能独立工作。
- Playwright 必须显式列依赖：CloakBrowser 是它的封装，不是替代品。
- CloakBrowser 内核是闭源二进制，但 0.6.5 免 license key；安装器从上游下载，不随本项目再分发。
- OCR 使用 `ddddocr`，本地运行，不联网；失败回退人工。

---

## 3. 运行时数据流

```text
请求（DOI / PMID / PMCID / arXiv / PII / URL）
        │
        ▼
[identifiers] 归一化
        │
        ▼
[metadata] 公开元数据 API（Crossref / OpenAlex / Europe PMC / arXiv）
  只取标题、DOI、PII、出版商、URL，不取全文
        │
        ▼
[webvpn] 路由
  ├─ arXiv：规范页面/PDF，直连，不需要 SCU 登录
  ├─ WebVPN 白名单：域名转写 / Elsevier PII 路由
  └─ CARSI：出版商机构登录 / 首次人工绑定
        │
        ▼
[auth] 仅出版商通道
  有效 Cookie → 复用
  交互式终端否则 SSO → 账号密码 → OCR 登录
  非交互无效会话 → login_required（提示 litget init）
        │
        ▼
[browser] CloakBrowser 0.6.5
  打开页面 → 等待挑战 → 必要时 --headed 人工
        │
        ▼
[institutional / assets]
  PDF / 正文 Markdown / 高清图 / 补充材料
        │
        ▼
输出目录 + JSON 结果
```

**没有 OA 分支。** 出版商全文走 SCU 通道，arXiv 走规范预印本页面/PDF；公开元数据 API 只用于解析和定位。

---

## 4. 模块地图

| 模块 | 职责 | 目标状态 |
| :--- | :--- | :--- |
| `cli.py` | 命令入口、JSON 输出、退出码、初始化钩子 | 保留 |
| `config.py` | 配置文件、路径、环境变量覆盖 | 重写为 config 文件 |
| `onboarding.py` | 首次配置（账号密码，可跳过） | 保留，改存 config |
| `terminal_auth.py` / `sm2.py` | IDaaS 协议、SM2、OCR/人工验证码、SSO 续期 | 保留 |
| `auth.py` | 会话编排、自动登录、失败冷却 | 保留 |
| `session_store.py` | `storage_state.json`、HTTP 客户端 | 保留 |
| `webvpn.py` | WebVPN v2 转写、白名单探测 | 保留 |
| `metadata.py` | Crossref/OpenAlex/Europe PMC 元数据 | 保留解析，作为纯元数据层 |
| `browser_auth.py` | CloakBrowser 上下文、Cookie/Storage State | 仅 CloakBrowser 0.6.5 |
| `captcha_ocr.py` | ddddocr 识别 | 保留，固定版本 |
| `institutional.py` | WebVPN/CARSI 页面、PDF、正文 | 保留 |
| `assets.py` | 图表/补充材料探测下载 | 保留 |
| `pdf.py` | PDF 校验与 Markdown 提取 | 保留 |
| `environment.py` | 平台/系统库检查 | 保留 |
| `setup_env.py` | Skill 安装、doctor、浏览器 | 保留，改 CloakBrowser/配置检查 |
| `errors.py` / `models.py` | 异常、JSON envelope | 保留 |

---

## 5. 目录与配置

### 5.1 用户目录

| 内容 | Windows | Linux |
| :--- | :--- | :--- |
| 配置（含账号密码） | `%APPDATA%\scu-lit\config.json` | `~/.config/scu-lit/config.json` |
| 会话/缓存/profile | `%LOCALAPPDATA%\scu-lit\` | `~/.local/share/scu-lit/` |
| CloakBrowser 内核 | `%LOCALAPPDATA%\scu-lit\browser\cloakbrowser\` | `~/.local/share/scu-lit/browser/cloakbrowser/` |
| 日志 | `%LOCALAPPDATA%\scu-lit\logs\` | `~/.local/share/scu-lit/logs/` |

配置与数据分离：升级/卸载程序时不应误删配置；`--purge` 才删除配置与凭据。

### 5.2 配置 schema（`config.json`）

```json
{
  "version": 1,
  "account": {
    "username": "2024xxxxxx",
    "password": "******"
  },
  "browser": {
    "headless": true,
    "challenge_wait_sec": 30
  },
  "network": {
    "timeout_sec": 25
  },
  "login": {
    "auto": true,
    "captcha_ocr": true
  }
}
```

- 账号密码**明文**保存在配置文件中（已由项目所有者授权，接受暴露风险）。
- Windows 使用当前用户 ACL，Linux `chmod 600`；原子写入（临时文件 + replace）。
- 日志、JSON 输出、异常信息必须脱敏，不打印密码/验证码/Cookie。
- 环境变量优先于配置文件，用于服务器/Agent 注入：
  - `LITGET_CONFIG_DIR`
  - `LITGET_DATA_DIR`
  - `LITGET_SCU_USERNAME`
  - `LITGET_SCU_PASSWORD`
  - `LITGET_OUTPUT_DIR`
  - `LITGET_LOG_LEVEL`

### 5.3 安装清单

`installation.json` 放在数据目录，记录：

- scu-lit / Playwright / CloakBrowser wrapper / OCR 版本；
- CloakBrowser 内核版本、路径与二进制信息；
- 安装时间、平台、Python；
- 卸载/更新用它判断“本工具安装的组件”，避免误删用户自装内容。

---

## 6. 安装、更新、卸载

### 6.1 安装

一条命令（PowerShell / Bash）：

1. 检测/安装 `uv`（如缺；使用官方安装脚本）；
2. `uv tool install --python 3.12` 安装 `scu-lit`，锁定：
   - `playwright==1.62.0`
   - `cloakbrowser==0.6.5`
   - `ddddocr==1.6.1`
3. 安装 CloakBrowser 内核到私有缓存（`python -m cloakbrowser install`，设置 `CLOAKBROWSER_CACHE_DIR`）；
4. 安装 Skill 到用户级目录；
5. 运行 `litget doctor`，检查平台、系统库、内核、配置；
6. 自动进入可跳过的首次配置。

平台：

- Windows 10/11 x64；Linux x64（含无桌面服务器）。
- 不使用 Docker。
- Linux 系统库缺失时由 `doctor`/安装器给出 apt 包列表；**不静默 sudo**。
- ARM 暂不承诺。

### 6.2 更新

- `uv tool install --force` 重建隔离环境，自动清理旧 Python 依赖；
- 只更新清单允许的版本；**禁止自动把 `cloakbrowser` 从 0.6.5 升到 0.7+**（0.7+ 需要 license）；
- CloakBrowser 内核按清单版本/路径检查；下载时校验和由 `cloakbrowser install` 验证，不一致才重新下载；
- 更新后重跑 `doctor` 与关键回归（登录、挑战、PDF）。

### 6.3 卸载

入口：`scripts/uninstall.ps1` / `scripts/uninstall.sh`（也可由 `litget uninstall` 做数据清理，再由脚本移除 uv tool 环境）。

默认：

- 删除 uv tool 环境（由卸载脚本在进程退出后执行）；
- 删除带安装标记的 Skill 副本；
- 删除私有 CloakBrowser 内核缓存；
- **保留**配置、凭据、会话、日志、用户下载文件。

`--purge`：

- 额外删除配置（含账号密码）、会话、profile、日志、私有缓存；
- 必须二次确认。

**永不默认删除**：系统 Chrome/Edge、uv、Playwright 共享 `ms-playwright`、用户工作区文件、用户自装组件。

---

## 7. 认证与冷启动

### 7.1 首次配置

- 安装后自动进入；可跳过；
- 用户输入川大学工号、密码；写入 `config.json`；
- 可选“立即验证登录”；
- 跳过则下次启动再次提醒。

### 7.2 冷启动登录顺序

1. 当前 `storage_state.json` 中的 WebVPN 会话有效 → 复用；
2. 静默 SSO 续期（IdP 登录态仍有效）；
3. 使用配置中的账号密码登录；
4. 验证码由 ddddocr 本地识别；失败回退终端人工；
5. OCR 不可用/失败且无 TTY → 返回 `scu_auth_required`（退出码 2）。

### 7.3 错误分类

- `captcha_required`：需要人工验证码；
- `invalid_credentials`：账号/密码错误，进入冷却；
- `account_locked` / `two_factor_required` / `password_change_required`：需用户处理；
- `login_busy`：并发登录锁。

---

## 8. 挑战处理

- 挑战处理由 **CloakBrowser 0.6.5** 独立完成；
- 打开页面后等待挑战自行通过（默认 30 秒，可配置）；
- 失败且桌面环境：提示 `--headed` 人工完成；
- 无 GUI 服务器：返回 `human_verification_required`（退出码 3），说明必须在有桌面环境处理；
- 不承诺所有出版商全自动；0.6.5 是免 key 旧内核，检测更新后可能失效。

---

## 9. SCU 通道路由

### 9.1 WebVPN v2

```text
escaped_host = host.lower().replace("-", "--").replace(".", "-")
https://https-{escaped_host}-443.webvpn.scu.edu.cn/{path}
```

- 白名单域名直接用 WebVPN；
- Elsevier/Lancet/Cell（`10.1016/*`）解析 PII，重写到
  `www.sciencedirect.com/science/article/pii/{PII}`；
- 非白名单/需要机构选择 → CARSI。

### 9.2 CARSI

- 首次机构绑定可能需人工；
- `litget open <id> --carsi` 打开可见浏览器，用户完成选择；
- Cookie 持久化到 `storage_state.json`。

### 9.3 arXiv

- arXiv ID 使用 arXiv API 解析元数据；
- 落地页固定为 `https://arxiv.org/abs/{id}`，PDF 为 `https://arxiv.org/pdf/{id}`；
- `scu_channel=arxiv`，`recommended_tier=arxiv_direct`，不需要 SCU 登录；
- 不把 arXiv 的 OpenAlex 会议/出版商落地页当作目标。

---

## 10. CLI 与错误码

命令：

- `litget info <id>`：元数据、出版商、SCU 路由建议；
- `litget pdf <id>`：下载并校验 PDF；
- `litget text <id>`：正文 Markdown（SCU HTML/PDF）；
- `litget assets <id>`：图表/补充材料；
- `litget init` / `auth login|status|logout`：账号与会话；
- `litget open <id> --carsi`：人工机构绑定；
- `litget doctor`：环境/内核/配置/登录诊断；
- `litget setup`：安装 Skill、检查组件、进入初始化；
- `litget uninstall [--purge]`：清理本工具安装的 Skill/私有缓存；`--purge` 含配置/凭据/会话。uv tool 环境由卸载脚本在进程退出后移除。

退出码：

| 码 | 含义 |
| :--- | :--- |
| 1 | 输入/配置错误 |
| 2 | 需要登录/凭据 |
| 3 | 人机验证无法自动完成 |
| 4 | 浏览器/CloakBrowser 不可用 |
| 5 | 网络/服务错误 |
| 6 | 配置/存储错误 |

所有命令输出 UTF-8 JSON；`--compact` 单行。

---

## 11. Skill 契约

Skill 只描述 `litget` 的命令调用：

- 适用场景：已有 DOI/PMID/PMCID/arXiv/PII/URL；
- 流程：`info` → `pdf`/`text`/`assets`；
- 只写命令、参数与输出读取方式；
- 登录、验证码、挑战、配置、OA 判断等内部细节不写入 Skill；
- 未登录时由 CLI 返回提示，Skill 让用户运行 `litget init` 后重试；
- 不负责安装公共检索工具，不提供检索/发现流程。

Skill 安装路径：

- `~/.agents/skills/literature-retrieval/`（唯一默认目标）
- `--skill-dir` 可覆盖为用户指定目录
- 旧版本写入的 `~/.gemini` / `~/.claude` / `~/.codex` 受管副本在安装时清理，不再新增

只替换带 `.scu-lit-install.json` 标记的副本；无标记目录先备份，不删除。

---

## 12. 迁移状态

代码已从 v0.3 的 OA-first / FlareSolverr / keyring 路径迁移到本文目标架构。执行清单、删除项与回归记录保留在：

`docs/dev/migration-from-v0.3.md`

架构评审与后续开发只看本文件；迁移文档只用于追溯切换过程，不作为规范。

---

## 13. 变更指南

| 要改什么 | 从哪里入手 | 不要做什么 |
| :--- | :--- | :--- |
| 新增出版商路由 | `webvpn.py` + `institutional.py` | 不要改 Skill 绕开路由 |
| 登录/验证码 | `terminal_auth.py`、`auth.py`、`captcha_ocr.py` | 不要把密码写入日志 |
| 配置/凭据 | `config.py`、`onboarding.py` | 不要把配置写进安装目录 |
| 浏览器/挑战 | `browser_auth.py` | 不要跨 0.6.5 自动升级 |
| 安装/卸载 | `scripts/install.*`、`scripts/update.*`、`setup_env.py` | 不要删除共享资源 |
| Skill/README | `skill/`、`README.md` | 不要写未实现的能力 |

---

## 14. 验收标准

1. Windows 10/11 x64 与 Linux x64 服务器一条命令安装；
2. 首次配置可跳过，跳过后再启动提醒；
3. 冷启动无会话时 OCR 自动登录，失败有明确回退；
4. CloakBrowser 0.6.5 能启动并对抽样出版商完成 PDF 下载；
5. 卸载不删共享资源；`--purge` 行为明确；
6. 全量测试通过，版本锁定可复现。

---

## 15. 参考

- MoviePilot：`cloakbrowser==0.6.5` + `playwright==1.62.0`，容器内 `python -m cloakbrowser install` 到私有缓存
  <https://github.com/jxxghp/MoviePilot>
- CloakBrowser：<https://github.com/CloakHQ/CloakBrowser>
- Playwright：<https://playwright.dev/python/docs/browsers>
- ddddocr：<https://github.com/sml2h3/ddddocr>
- 本地治理原则：`docs/PRINCIPLES.local.md`（仅本地、人工授权）
