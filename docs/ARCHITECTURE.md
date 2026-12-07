# scu-litget 目标架构设计文档

- 状态：**现行架构（v1.0.0）**
- 适用范围：`scu-litget` 的单二进制主控、单一根目录存储、安全凭据、SCU 统一认证、WebVPN/CARSI 通道路由、三层渐进披露、全生命周期管理与外部 Skill 暴露
- 优先级：**`docs/PRINCIPLES.local.md` > 本文件 > `README.md` / 其他设计文档 / Skill 定义 / 安装脚本 / 代码实现**

---

## 1. 产品定位与输入边界

`scu-litget` 专职服务于一件事：**通过用户合法持有的四川大学机构权限通道（WebVPN / CARSI），为 AI Agent（兼顾人工终端运维）提供稳定、分层渐进的学术文献获取能力（题录路由卡、结构化全文切片、原版 PDF、高清图表与补充材料）**。

- **输入契约**：调用方已确定的具体目标文献标识（不负责关键词检索或文献发现）：
  - 文章落地页 URL（如 ScienceDirect / Nature / Springer / Wiley / Science / IEEE 等）
  - DOI（如 `10.1038/s41586-024-07487-w`）
  - PMID / PMCID / Elsevier PII（及兼容解析 arXiv ID）
- **适用边界**：对外文档与 Skill 声明中明确引导仅用于受限订阅文献，不建议用于开放获取（OA）文献以免造成机构通道不必要的延迟与负载；若调用方实际传入公开文献标识，程序按标准管线兼容返回结果，不人为报错阻断。

---

## 2. 技术栈与组件职责分层

严格遵循“**主控与功能首选 `Rust`，`Python` 更简单易维护时辅用，避免同一业务模型跨语言双份维护**”原则：

### 2.1 双层架构切分（单一真相源）

| 层级 / 组件 | 语言 / 版本 | 核心职责 | 归属与位置 |
| :--- | :--- | :--- | :--- |
| **`scu-litget` 主控程序** | **Rust（2021 Edition）** 单二进制 | **唯一外部入口与状态所有者**：CLI 解析、纯净 UTF-8 JSON `stdout` 信封與退出码映射、单一根目录收拢、配置与 AEAD 加密凭据分离存储、本机独占权限控制、防锁号熔断、SM2/SM3 直连 `id.scu.edu.cn` 免二次验证登录与无损续期、WebVPN v2 编解码与 ACL 探测、CARSI WAYFless URL 生成、公开元数据聚合（**L1 缓存**）、Markdown 大纲构建与行段/章节子树切片（**L2 渲染**）、500MB 配额 LRU 淘汰、`manifest.json` 外部副作用记账及 `init`/`upgrade`/`uninstall`/`doctor` 全生命周期管理 | `<ROOT>/bin/scu-litget(.exe)` |
| **宿主前置底座** | OS 系统库 + 宿主 `Python 3.11~3.13`（或全局 `uv`） | Linux 图形/安全基础动态库与字体、Windows 系统运行库、通用 Python 基础解释器；**不打包捆绑、不私有化重复安装**，缺失或版本不兼容时由 `doctor`/`init` 精准提示用户手动安装 | 操作系统宿主环境 |
| **私有工作层（`worker`）** | **Python（内部私有 `.venv`）** | **无状态受管执行引擎**（由 Rust 编译期内嵌按版本释放至 `<ROOT>/runtime/worker/`，经 stdin/stdout 单行 JSON IPC 受控调用，**不持有任何配置/凭据/路由状态**）：驱动受控浏览器会话、执行 HTML/双栏 PDF 全文提取、探测 L3 资产句柄清单、按指定句柄导出文件、离线识别 4 位登录验证码 | `<ROOT>/runtime/venv/` + `<ROOT>/runtime/worker/` |
| **专用仿真浏览器内核** | **CloakBrowser `0.6.5`** + **Playwright `1.62.0`** | **严格锁定免商业授权且免注册 Key 的内核版本范围**（对应 Chromium `146.0.0.0`，对外诊断标识统一采用中性代号 `chromium-146 (engine/0.6.5)`）；强制注入 `CLOAKBROWSER_AUTO_UPDATE=false`，严禁自动跨版本升级 | wrapper 在私有 `.venv`；内核收拢于 `<ROOT>/runtime/browser/` |
| **辅助解析组件** | `pymupdf>=1.24.0`、`pymupdf4llm>=0.0.17`、`beautifulsoup4>=4.12.0`、`lxml>=5.0.0`、`ddddocr==1.6.1` | PDF `%PDF-` 魔数与页数强校验、双栏 PDF 页面锚点结构化 Markdown 转换、DOM 章节与高清原图提取、统一认证 4 位图形验证码本地离线识别 | `<ROOT>/runtime/venv/`（安装全程 `--no-cache` 零外部缓存残留） |
| **外部受管 Skill** | `SKILL.md` | 向宿主 Agent 声明定位、OA 边界、L1/L2/L3 调用语法与返回契约；**严禁暴露反检测、指纹伪装、验证绕过等敏感词汇** | `~/.agents/skills/scu-litget/SKILL.md`（SHA256 记录于 `manifest.json`） |

---

## 3. 单一根目录存储与外部副作用记账

### 3.1 内部全收拢目录布局（`<ROOT>`）

- **Linux**：`~/.scu-litget`
- **Windows**：`%LOCALAPPDATA%\scu-litget`（**严禁使用 `Roaming` / `%APPDATA%`**）
- **测试隔离覆盖**：支持 `SCU_LITGET_HOME` 环境变量整体重定向 `<ROOT>`。

```text
<ROOT>/                                 # Linux 0700 私有根目录
├── bin/
│   └── scu-litget(.exe)                # Rust 主控单二进制
├── config.json                         # 普通非敏感配置（超时、挑战等待、缓存配额默认 500MB 等，严禁含密码）
├── credentials.enc                     # 物理分离的加密凭据（本机特征派生密钥 ChaCha20-Poly1305 + 0600 / Windows 独立 ACL）
├── manifest.json                       # 外部副作用精准账本（外部 Skill 路径+SHA256、入口垫片/软链、PATH 注入锚点、组件版本）
├── state/                              # 会话与运行态（敏感文件同等 0600 / Windows 独立 ACL）
│   ├── storage_state.json              # id.scu.edu.cn / webvpn.scu.edu.cn / 出版商持久化 Cookie
│   ├── idaas_token.json                # IDaaS 短期 access_token（供免密无损续期）
│   ├── auth_failure.json               # 连续认证失败计数与冷却退避熔断状态
│   ├── onboarding.json                 # 首次初始化完成/跳过标记
│   ├── acl_cache.json / site_list.json # WebVPN 白名单与图书馆导航缓存
│   ├── carsi_bound.json / device_id    # CARSI 域绑定时间戳与稳定设备标识
│   └── session.lock / runtime.lock     # 跨进程会话互斥锁与运行实例检测锁
├── cache/                              # 文献本地幂等缓存（默认 500MB 配额 LRU 自动清理，支持 --refresh 显式刷新）
│   └── <canonical_slug>/
│       ├── meta.json                   # [L1] 归一化元数据、摘要、SCU 通道路由与资源概览
│       ├── fulltext.md                 # [L2] 经完整性校验的结构化全文 Markdown
│       ├── fulltext_meta.json          # [L2] 提取来源、页数与时间戳
│       └── assets_manifest.json        # [L3] PDF/高清图表/补充材料稳定句柄清单（仅存句柄与源 URL，不缓存二进制文件）
└── runtime/                            # 自动私有托管运行时组件
    ├── venv/                           # 私有 Python 虚拟环境（零外部缓存残留）
    ├── worker/                         # 按主程序版本同步释放的无状态 Python worker
    ├── browser/                        # CloakBrowser 0.6.5 私有内核二进制
    └── browser-profile/                # 持久化浏览器 Profile 目录
```

### 3.2 `manifest.json` 外部副作用追踪

所有落盘于 `<ROOT>` 之外的操作均须写入 `<ROOT>/manifest.json`：
1. **外部 Skill 文件**：记录完整路径（默认 `~/.agents/skills/scu-litget/SKILL.md`）与写入时的 `SHA256`；
2. **全局命令入口**：记录软链接或轻量转发垫片（如 `~/.local/bin/scu-litget(.exe)`）路径与 `SHA256`；
3. **用户级 `PATH` 注入锚点**：记录 Windows `HKCU\Environment\Path` 注入条目或 Linux Shell Profile（`~/.profile` / `~/.bashrc` / `~/.zshrc`）带起止锚点标记块的位置。

---

## 4. 核心业务与安全设计

### 4.1 凭据加密、零泄漏与防锁号熔断
- **加密分离存储**：读取本机固有标识（Windows `MachineGuid` + 当前用户名；Linux `/etc/machine-id` + UID）结合固定应用域分隔符经 SHA-256 派生 256-bit 密钥，以 `ChaCha20-Poly1305` AEAD 加密 `{username, password}` 写入 `credentials.enc`，并立即执行 `0600` / `icacls /inheritance:r /grant:r <USER>:F`。若机器迁移导致解密失败，优雅降级为“凭据未就绪”引导重新执行 `init`，绝不崩溃或破坏 `config.json`。
- **全程零泄漏**：CLI 严禁提供任何明文密码参数；非交互注入仅支持 `--password-stdin`（或受控环境变量），交互终端使用隐藏回显输入。输出层统一对学工号（`2026****5056`）与手机号掩码，严禁在 `stdout`/`stderr`/日志/异常堆栈中回显密码、验证码、Cookie、`access_token` 或 CAS `ticket`。
- **防锁号熔断**：密码被上游拒绝立即进入 `300s` 冷却；机构自动认证连续失败达阈值（默认 `3` 次）自动触发指数退避熔断（`300s -> 900s -> 1800s`），熔断期内拒绝后台自动重试并返回 `scu_auth_required (cooldown_active)`，仅人工显式交互重输密码可解除。

### 4.2 四级无感认证与通道路由（纯 Rust 控制）
1. **存活复用**：检查 `storage_state.json` WebVPN 会话存活（45s 本地缓存）→ 直接复用；
2. **根 Cookie 无损续期**：将 WebVPN `auth/start` 返回地址经 `from_webvpn_url` 还原为公网直连 `https://id.scu.edu.cn/...`，携带存活根 Cookie 第 0 跳换取 CAS `ticket`（HTTP `User-Agent` 严格对齐 `Chrome/146.0.0.0`，规避 CARSI SSO `code: 827`）；
3. **令牌重绑续期**：使用 `idaas_token.json` 向 `POST /api/bff/v1.2/commons/session/save` 发送显式 `b"{}"` 重种根 Cookie 后换票；
4. **直连自动登录与交互兜底**：使用加密凭据 + Rust 原生 SM2（`0x04||C1||C2||C3` Base64）+ 本地验证码 OCR 完成免 2FA 直连登录；极端风控触发二次认证时，交互终端支持 24-bit ANSI 验证码渲染与短信/动态口令输入，非交互环境立即快速失败。

### 4.3 并发互斥、挑战降级与结构化失败诊断
- **互斥串行**：涉及会话或持久浏览器的操作均受 `state/session.lock` 保护；并发冲突超时立即返回退出码 `4`（`browser_busy`）。
- **挑战降级**：
  - 检出动态等待型门禁（`js_interstitial_challenge`）时优先自动等待消解，并对 Cloudflare Turnstile 尝试一次可见交互（不处理 reCAPTCHA/hCaptcha 图像题），默认最长 `30s`；
  - 检出交互验证门禁（`interactive_verification_gate`）、静态访问限制（`waf_access_restricted`）或等待超时未消解时：
    - **能否拉起窗口由实际 headed 启动结果决定**：不预先依赖 `has_gui` / `is_tty`；worker 实际尝试拉起可视化浏览器窗口（`--headed`），成功则等待人工完成验证并持久化会话；
    - **headed 启动失败（无图形环境 / 服务会话 / 无窗口站权限）**：立即快速失败，返回退出码 `3`（`human_verification_required`，`reason=gui_unavailable`）；
  - 检出硬性访问限制（`access_blocked`）或 Cloudflare 源站不可达（`cf_origin_unreachable`）时：属于不可点击的上游限制，立即以退出码 `5`（`service`）返回结构化诊断，不弹窗空等；
  - **CARSI 通道回退**：WebVPN 出现硬性限制、源站不可达、未消解挑战、HTTP 401/403/418/429、导航超时或正文/PDF 提取失败时，若 L1 已生成 `carsi_sso_url` 与可构造的直连出版商 URL，worker 自动用同一文献重试一次 CARSI；成功后持久化 CARSI 会话，L1 路由卡仍保留 WebVPN 选择。
- **禁止静默失败**：任何抓取失败必须返回包含 `url`、`stage`、`challenge_type`、`http_status` 与中性 `browser` 标识（`chromium-146 (engine/0.6.5)`）的结构化诊断 JSON；落盘前强制校验内容完整性，拒绝缓存空文本、门禁错误页或损坏 PDF。

### 4.4 文献三层渐进披露管线
基于归一化 `canonical_slug`（DOI > PII > PMCID > PMID > URL 摘要）在 `<ROOT>/cache/<slug>/` 构建幂等缓存：
- **L1（`scu-litget info <id>`）**：纯 Rust 并发聚合 OpenAlex / Europe PMC / NCBI IDConv / Crossref 与通道路由判定，写入并读取 `meta.json`，返回题录摘要、可获取资源概览（通道类型、本地 L2/L3 缓存命中态、已知标识符完备度）与后续 `next_commands` 路由指引。
- **L2（`scu-litget text <id>`）**：缓存完整结构化全文至 `fulltext.md`（优先提取出版商正文 DOM 章节，不足时自动提取 PDF 页面锚点 Markdown 并立即清理临时 PDF）；Rust 从缓存构建嵌套章节大纲与 1-based 行号区间，默认返回大纲，支持 `--lines START:END`、`--sections "..."` 子树合并切片或 `--full` 整篇全文读取（可选 `-o <dir>` 同步导出 Markdown 文件）。
- **L3（`scu-litget assets <id>` / `scu-litget pdf <id>`）**：探测模式仅将原版 PDF（`pdf-main`）、高清图表（`fig-*`/`ext-fig-*`）与补充材料（`supp-*`）稳定句柄清单缓存至 `assets_manifest.json`（**不缓存二进制文件**）；下载模式强制校验目标路径边界安全（防 `..` 路径穿越），支持按指定句柄（`--ids`）、类别（`--types`）、名称（`--names`）选择导出或通过 `--download --all` 全量导出至目标目录。

---

## 5. 全生命周期与退出码契约

### 5.1 生命周期命令
- **安装（`scripts/install.ps1` / `scripts/install.sh`）**：落地 `<ROOT>/bin/scu-litget(.exe)`、配置入口垫片与用户级 `PATH`（记入 `manifest.json`），在交互终端自动触发 `scu-litget init`。
- **初始化（`scu-litget init`）**：校验宿主前置环境、自动构建内部私有 `.venv` 与浏览器内核、同步受管 Skill 并引导录入凭据；TTY 支持 `--skip` 跳过并在下次交互启动时重入，**非交互环境未就绪时严禁阻塞等待输入，立即快速失败返回退出码 `2`**。
- **更新（`scu-litget upgrade` / `update`）**：先检测 `state/runtime.lock`，**若程序正在运行则提示等待结束后再更新（退出码 `4`）**；空闲时按组件版本增量更新二进制、worker 与私有依赖，清理废弃旧组件并刷新 `manifest.json`。
- **卸载（`scu-litget uninstall`）**：终止内部受管残留进程，依据 `manifest.json` 精准回滚外部 Skill、全局入口垫片与 `PATH` 注入锚点，最后彻底删除 `<ROOT>` 根目录（Windows 下含自身二进制延迟无痕自清理）。

### 5.2 纯净 JSON 输出与退出码映射

所有命令 `stdout` 仅输出纯净 UTF-8 JSON（`{"ok": true, "data": ..., "meta": ...}` 或 `{"ok": false, "error": {"kind": ..., "message": ..., "hint": ..., "details": ...}}`），日志与交互一律走 `stderr`：

| 退出码 | 错误类别 (`error.kind`) | 语义说明 |
| :--- | :--- | :--- |
| `0` | — | 执行成功（`ok: true`） |
| `1` | `input` | 标识符无法识别、参数组合非法或导出路径越界 |
| `2` | `scu_auth_required` / `init_required` | 未完成初始化/未配凭据（非交互快速失败）、处于防锁号冷却熔断期、验证码未识别或上游要求人工二次认证 |
| `3` | `human_verification_required` | 目标站点访问验证未自动通过，且可视窗口无法拉起或窗口内验证未完成（含 `url`、`stage`、`challenge_type`、`http_status`、`browser`；`reason=gui_unavailable` 表示环境无法拉起窗口） |
| `4` | `environment_unavailable` / `browser_busy` / `runtime_busy` | 宿主前置环境缺失、私有运行时/浏览器内核未就绪、持久会话锁正被占用或 `upgrade` 时程序正在运行 |
| `5` | `service` | 目标页面无可用全文/PDF、资产下载校验未通过或上游网络异常（含完整结构化诊断字段） |
| `6` | `config` | 配置文件格式损坏或根目录权限写入失败 |
