# scu-litget 架构设计文档

- 状态：**现行目标架构 v2**（2026-12-06）
- 适用范围：`scu-litget` 的安装、配置、SCU 统一认证、WebVPN/CARSI 抓取、Skill 与后续维护
- 优先级：**`docs/PRINCIPLES.local.md` > 本文件 > README / Skill / 代码注释**

---

## 1. 产品定位与输入边界

`scu-litget` 专职做一件事：**借助用户合法的四川大学机构账号（WebVPN / CARSI），稳定获取目标非公开出版商文献的网页全文、原版 PDF、高清图表与补充材料**。

- **输入契约**：调用方（AI Agent 或研究人员）已确定的目标出版商文献标识符：
  - DOI（如 `10.1038/s41586-024-07487-w`、`10.1016/j.cell.2020.04.011`）
  - PMID / PMCID（自动解析对应出版商 DOI 与落地页）
  - Elsevier PII
  - 出版商文章 URL
- **明确不负责的功能**：不负责关键词检索、文献发现、引文分析，也不负责 arXiv 等无需川大机构权限的公开预印本抓取（传入 arXiv 标识将直接返回退出码 `1` 与明确边界提示）。

---

## 2. 组件构成与职责

| 组件 | 性质 | 职责 | 安装位置 |
| :--- | :--- | :--- | :--- |
| **Skill (`scu-litget`)** | 文档 | 向 Agent 声明适用边界与 CLI 命令参数；不暴露底层防检测细节 | `~/.agents/skills/scu-litget/` |
| **`scu_litget`** | Python CLI 包 | 唯一业务主体：配置、直连统一认证、无损续期、WebVPN/CARSI 路由、PDF/正文/图表提取 | `uv tool` 隔离环境 |
| **Playwright `1.62.0`** | Python 依赖 | 浏览器协议与上下文驱动层、下载拦截与 Storage State 同步 | 与 `scu-litget` 同环境 |
| **CloakBrowser `0.6.5`** | 仿真 Chromium 内核 | 唯一反检测浏览器内核（免商业 license 的锁定版本）；承载挑战等待与出版商页面操作 | wrapper 在 `uv` 环境；内核在私有数据目录 |
| **`ddddocr==1.6.1`** | Python 依赖 | 本地离线识别川大统一身份认证 4 位图形验证码 | 与 `scu-litget` 同环境 |

---

## 3. 运行时数据流

```text
请求（DOI / PMID / PMCID / PII / 出版商 URL）
        │
        ▼
[identifiers] 归一化校验（拦截非出版商/arXiv 输入）
        │
        ▼
[metadata] 公开元数据 API（OpenAlex / Europe PMC / NCBI IDConv / Crossref）
  仅解析标题、DOI、Elsevier PII 与出版商落地页 URL，不抓取全文
        │
        ▼
[webvpn] 机构通道路由
  ├─ WebVPN 白名单：WebVPN v2 域名转写 / Elsevier PII -> ScienceDirect / Nature -> SpringerLink
  └─ CARSI：非白名单出版商机构登录（必要时 `scu-litget open --carsi` 首次人工绑定）
        │
        ▼
[auth / terminal_auth] 分级无感认证（支持终端交互与 Agent 非交互后台）
  0. WebVPN 会话存活检查（45s 本地状态缓存） → 直接复用
  1. 无损 SSO 续期（直连 `id.scu.edu.cn` 根 Cookie → 持久化的 `access_token` 重绑 Cookie）
  2. 直连 `https://id.scu.edu.cn` 自动登录（已存账号密码 + SM2 + 本地 OCR + `session/save` 空对象 `b"{}"`）
     → 第 0 跳签发 CAS 票据，规避 WebVPN 反代引发的二次认证
  3. 极端风控兜底：交互式终端支持图形验证码字符画与短信/动态口令二次认证；非交互快速失败
        │
        ▼
[browser_auth] CloakBrowser 0.6.5 持久上下文（注入 `storage_state.json` Cookie）
  打开目标出版商页 → 自动等待 JS 挑战通过 → 超限则桌面提示 `--headed` / 无 GUI 返回退出码 3
        │
        ▼
[institutional / assets / pdf]
  原版 PDF（`%PDF-` + PyMuPDF 页数强校验） / 网页与 PDF 结构化 Markdown / 高清原图与补充材料
        │
        ▼
落盘文件 + 纯净 UTF-8 JSON 输出
```

---

## 4. 模块地图（`src/scu_litget/`）

| 模块 | 职责 |
| :--- | :--- |
| `cli.py` | `scu-litget` 命令解析、初始化钩子、纯净 JSON 输出与退出码映射 |
| `config.py` | 用户配置目录与数据目录管理（含旧版 `scu-lit` 目录自动无损迁移）、凭据读写、环境变量覆盖 |
| `onboarding.py` | 可跳过的首次账号初始化引导与状态记录 |
| `terminal_auth.py` / `sm2.py` | 直连 `id.scu.edu.cn` SM2 登录、`b"{}"` 会话绑定、跨源安全重定向跟随、无损续期及短信/OTP 兜底 |
| `auth.py` | 会话状态机、文件锁防并发登录、密码错误 300s 冷却保护、中途过期自动重登重试 |
| `session_store.py` | `storage_state.json` Cookie 合并与 `idaas_token.json` 令牌持久化 |
| `webvpn.py` | 川大 WebVPN v2 主机名编解码与白名单 ACL 缓存探测 |
| `identifiers.py` / `metadata.py` | 标识符解析归一化与出版商落地页/PII 定位 |
| `browser_auth.py` / `gates.py` | CloakBrowser `0.6.5` 持久上下文（禁用自动更新提示）、反爬挑战与登录门禁分类检测 |
| `institutional.py` | 机构通道 PDF 多策略获取（含中间页跳转解析）与 HTML/PDF 章节级 Markdown 提取 |
| `assets.py` | 出版商高清原图 URL 升级探测、补充材料识别、选择性下载与本地 PDF 内嵌图兜底 |
| `pdf.py` | PDF 魔数与页数校验、`pymupdf4llm` 页面锚点 Markdown 提取（屏蔽标准输出杂音） |
| `environment.py` / `setup_env.py` | 平台/GUI/Linux 依赖检测、Skill 受管安装卸载（自动清理旧 `literature-retrieval` 受管副本）、`doctor` 诊断 |
| `errors.py` / `models.py` | 结构化异常（含 URL、挑战类型、浏览器标识、HTTP 状态码）与标准 JSON 信封 |

---

## 5. 目录、配置与安装卸载规范

### 5.1 目录布局

| 内容 | Windows | Linux |
| :--- | :--- | :--- |
| 配置文件（含账号密码） | `%APPDATA%\scu-litget\config.json` | `~/.config/scu-litget/config.json` |
| 会话 / 令牌 / 缓存 | `%LOCALAPPDATA%\scu-litget\` | `~/.local/share/scu-litget/` |
| CloakBrowser 私有内核 | `%LOCALAPPDATA%\scu-litget\browser\cloakbrowser\` | `~/.local/share/scu-litget/browser/cloakbrowser/` |
| 全局 Agent Skill | `~/.agents/skills/scu-litget/` | `~/.agents/skills/scu-litget/` |

> 若检测到旧版 `scu-lit` 配置或数据目录且新目录尚未创建，`config.py` 会在首次运行时自动无损迁移目录，无需重新录入账号或重下 500 MB 浏览器内核。

### 5.2 安装、更新与卸载

- **安装**：已有 `uv` 时直接执行 `uv tool install --python 3.12 git+https://github.com/refined-fish/scu-lit.git` 与 `scu-litget setup`；零环境机器可使用 `scripts/install.ps1` / `scripts/install.sh` 一键完成 `uv` 安装、历史 `scu-lit` 环境清理、私有 CloakBrowser `0.6.5` 内核下载、`~/.agents/skills/scu-litget/` 部署与 `scu-litget init` 引导。
- **更新**：日常直接使用 `uv tool upgrade scu-litget`（`uv` 自动拉取最新代码并移除废弃 Python 依赖，严禁将 `cloakbrowser` 跨版本升级至 `0.7+`；下次运行 `scu-litget` 时 `ensure_managed_skill_up_to_date` 会自动对比版本号并静默同步全局 Skill）。
- **卸载**：执行 `scu-litget uninstall` + `uv tool uninstall scu-litget`（或运行 `scripts/uninstall.ps1` / `scripts/uninstall.sh`）：默认清除本项目程序、受管 Skill、私有 CloakBrowser 内核与 profile、以及本项目产生的凭据与会话（传 `--keep-config` 可显式保留配置）；**永不删除**系统 Chrome/Edge、`uv`、Playwright 共享 `ms-playwright`、用户工作区文件及非受管自装组件。

---

## 6. CLI 命令与退出码契约

| 退出码 | 错误类型 (`error.kind`) | 含义 |
| :--- | :--- | :--- |
| `0` | — | 成功（`ok: true`） |
| `1` | `input` | 标识符无法识别、超出职责范围（如 arXiv）或命令行参数错误 |
| `2` | `scu_auth_required` | 未初始化凭据、密码冷却中、OCR 未能识别或上游要求人工二次认证 |
| `3` | `human_verification_required` | 目标出版商反爬挑战未自动通过（返回 `url`、`challenge_type`、`browser`、`http_status`） |
| `4` | `browser_unavailable` / `gui_unavailable` | CloakBrowser 内核未安装或无桌面环境调用可视化命令 |
| `5` | `service` | 出版商页面无可用 PDF 或上游网络异常（含 HTTP 状态与 URL 诊断信息） |
| `6` | `config` / `config_write_failed` | 配置文件损坏或权限无法写入 |
