# scu-litget

`scu-litget` 是一个面向 AI Agent 与科研命令行工作流的四川大学机构学术文献分层获取工具：给定具体的目标文献落地页 URL、DOI、PMID、PMCID 或 Elsevier PII（兼容 arXiv ID），通过四川大学机构权限通道（WebVPN / CARSI）按三层渐进方式获取题录路由卡、结构化全文切片或完整全文、原版 PDF、高清图表与补充材料。

> 本工具专为需要机构订阅权限的非公开文献设计；对于已知开放获取（Open Access）的公开文献，建议优先使用轻量公开工具以减少不必要的等待开销。架构设计见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 1. 环境要求与安装

### 1.1 前置环境
- **操作系统**：Windows 10/11 x64 或 Linux x64（支持桌面图形环境与无桌面 SSH 服务器）。
- **通用底座（复用宿主环境）**：
  - 宿主需安装兼容版本的 `Python 3.11~3.13`（或安装全局 `uv` 并执行 `uv python install 3.12`）；
  - Linux 无头服务器需具备基础浏览器系统动态库与字体（缺失时运行 `scu-litget doctor` 会输出精确的系统包安装命令）；Windows 需具备常规 VC++ 运行库。
- **私有托管依赖**：项目专属 Python 虚拟环境与专用浏览器内核由主程序自动拉取并隔离在内部单一根目录下，不污染宿主全局环境。

### 1.2 单行远程安装

```powershell
# Windows PowerShell
irm https://raw.githubusercontent.com/refined-fish/scu-litget/main/scripts/install.ps1 | iex

# Linux
curl -LsSf https://raw.githubusercontent.com/refined-fish/scu-litget/main/scripts/install.sh | bash
```

### 1.3 本地源码构建安装与安装脚本参数

```powershell
# Windows 本地源码编译安装
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Local [-SkipInit] [-Browser install|skip|none]

# Linux 本地源码编译安装
bash ./scripts/install.sh --local [--skip-init] [--browser=install|skip|none]
```

- `-Local` / `--local`：从当前本地仓库源码编译 Release 单二进制并安装（需本机已装 `Rust` 工具链）。
- `-SkipInit` / `--skip-init`：仅落地程序、配置环境变量、部署 Skill 与运行时，跳过交互式账号密码录入。
- `-Browser` / `--browser`：浏览器内核准备策略，`install`（默认下载校验）、`skip`（仅建虚拟环境跳过内核下载）或 `none`（离线快速自检）。

---

## 2. 目录结构、配置文件与环境变量

### 2.1 单一根目录与文件路径

所有程序本体、配置、加密凭据、会话、文献缓存与私有运行时均统一收拢在单一根目录下（可通过环境变量 `SCU_LITGET_HOME` 覆盖）：

- **Windows 默认根目录**：`%LOCALAPPDATA%\scu-litget\`（即 `C:\Users\<用户名>\AppData\Local\scu-litget\`，绝不使用 `Roaming` 目录）
- **Linux 默认根目录**：`~/.scu-litget/`

| 路径（相对于根目录） | 用途说明 |
| :--- | :--- |
| `bin/scu-litget(.exe)` | 主控单二进制可执行文件 |
| `config.json` | **普通非敏感配置文件**（超时、缓存容量上限、登录冷却参数等；**严禁在其中手写账号或密码**，否则程序将拒绝加载） |
| `credentials.enc` | **独立加密凭据文件**（由 `init` 或 `auth save` 自动加密生成并设置当前用户独占权限） |
| `manifest.json` | 外部副作用记账文件（记录部署至 `~/.agents/skills/scu-litget/SKILL.md` 的哈希、入口垫片及 `PATH` 注入锚点） |
| `state/` | 持久会话 Cookie（`storage_state.json`）、短期续期令牌（`idaas_token.json`）、防锁号冷却状态（`auth_failure.json`）及互斥锁 |
| `cache/` | 本地文献幂等缓存（按文献归一化标识存放 L1 元数据、L2 全文 Markdown 与 L3 句柄清单；**不缓存重型二进制文件**） |
| `runtime/` | 私有隔离 Python `.venv`、内部无状态 `worker` 脚本及专用浏览器内核与 Profile |

### 2.2 `config.json` 可配置项完整说明

配置文件位于 `%LOCALAPPDATA%\scu-litget\config.json`（Windows）或 `~/.scu-litget/config.json`（Linux），首次执行 `scu-litget init` 时自动生成默认文件，也可参考 [config.example.json](config.example.json) 按需调整：

```json
{
  "version": 1,
  "default_output_dir": "./downloads",
  "cache": {
    "max_mb": 500
  },
  "browser": {
    "headless": true,
    "challenge_wait_sec": 30.0,
    "timeout_sec": 35.0
  },
  "network": {
    "timeout_sec": 25.0
  },
  "login": {
    "auto": true,
    "captcha_ocr": true,
    "max_failures": 3,
    "base_cooldown_sec": 300
  }
}
```

| 配置键 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `version` | 整数 | `1` | 配置文件版本号（固定为 `1`）。 |
| `default_output_dir` | 字符串（可选） | `"./downloads"` | 执行 `pdf`、`assets --download` 或 `text -o` 未显式指定 `-o` 时的默认导出目录。 |
| `cache.max_mb` | 整数 | `500` | **本地缓存容量上限（单位 MB）**。每次写入缓存后自动统计 `cache/` 大小，超出上限时按最近最少使用（LRU）自动清理最旧文献缓存；设为 `0` 则不做容量淘汰。 |
| `browser.headless` | 布尔值 | `true` | 默认是否以无头后台模式启动浏览器（设为 `false` 则每次抓取均显示浏览器窗口）。 |
| `browser.challenge_wait_sec` | 浮点数 | `30.0` | 遇到出版商站点动态访问校验页时的最长自动等待秒数。 |
| `browser.timeout_sec` | 浮点数 | `35.0` | 浏览器单步页面导航与资产下载请求的超时秒数。 |
| `network.timeout_sec` | 浮点数 | `25.0` | 公开元数据接口与统一身份认证 HTTP 请求的超时秒数。 |
| `login.auto` | 布尔值 | `true` | 机构会话过期时是否允许使用已保存的加密凭据自动重新登录。 |
| `login.captcha_ocr` | 布尔值 | `true` | 登录川大统一身份认证时是否启用本地离线图形验证码识别。 |
| `login.max_failures` | 整数 | `3` | 连续认证失败触发指数退避熔断的阈值次数（防止异常重试锁号）。 |
| `login.base_cooldown_sec` | 整数 | `300` | 密码校验失败或达到连续失败阈值时的初始冷却秒数（后续连续失败按指数倍增，封顶 `3600` 秒）。 |

### 2.3 环境变量覆盖（可选）

详见 [.env.example](.env.example)：

| 环境变量 | 作用说明 |
| :--- | :--- |
| `SCU_LITGET_HOME` | 覆盖默认的单一根目录路径（如挂载至大容量数据盘或隔离测试沙箱）。 |
| `SCU_LITGET_USERNAME` | 临时覆盖或提供川大学工号（与 `SCU_LITGET_PASSWORD` 配合生效）。 |
| `SCU_LITGET_PASSWORD` | 非落盘方式提供川大统一身份认证密码（全程脱敏不回显）。 |
| `SCU_LITGET_OUTPUT_DIR` | 覆盖默认文件导出目录（优先级高于 `config.json` 中的 `default_output_dir`，低于命令行 `-o`）。 |
| `SCU_LITGET_SKILL_DIR` | 覆盖全局受管 Skill 的默认部署路径（默认 `~/.agents/skills/scu-litget`）。 |
| `SCU_LITGET_GUI` | 强制指定当前环境是否具备桌面图形界面（`1`/`true` 视为有桌面，`0`/`false` 视为无桌面；用于 `doctor`/`open` 判断，headed 兜底以实际窗口启动结果为准）。 |

---

## 3. 命令行完整用法与全部参数参考

所有子命令向 `stdout` 输出纯净 UTF-8 JSON，日志与交互提示仅输出至 `stderr`。
- **全局选项**：
  - `--compact`：输出单行紧凑 JSON（适合脚本与 AI Agent 解析；不加则输出带缩进的易读多行 JSON）。
  - `-V, --version`：打印程序版本号。
  - `-h, --help`：查看命令或子命令帮助。
- **并发提示**：涉及持久化浏览器或认证会话的操作（`text` 未命中缓存时、`assets`、`pdf`、`open`）共享同一会话互斥锁，请串行执行。
- **通道自动回退**：当 L1 路由选择 WebVPN，但 WebVPN 返回硬性限制、源站不可达、未消解挑战或导航/正文提取失败时，程序会在已生成 CARSI WAYFless URL 的前提下自动用同一文献重试一次 CARSI，无需手动加 `--carsi`；成功后持久化 CARSI 会话。

---

### 3.1 文献三层渐进获取命令（Agent 与人工通用）

#### （1）`scu-litget info` —— [L1] 元数据、摘要、资源概览与通道路由卡

```powershell
scu-litget info "<identifier>" [--refresh] [--compact]
```
- `<identifier>`：目标文献落地页 URL、DOI、PMID、PMCID、Elsevier PII 或 arXiv ID。
- `--refresh`（别名 `--no-cache`）：忽略本地 L1 缓存，强制重新请求公开元数据接口并更新路由卡。

#### （2）`scu-litget text` —— [L2] 全文 Markdown 缓存、大纲、切片与整篇全文获取

```powershell
# 默认：缓存全文并返回章节大纲与 1-based 行号区间
scu-litget text "10.1038/s41586-024-07487-w" --compact

# 按行号区间或章节标题子树精确切片
scu-litget text "10.1038/s41586-024-07487-w" --lines 120:260 --compact
scu-litget text "10.1038/s41586-024-07487-w" --sections "Methods,Discussion" --max-chars 20000 --compact

# 获取整篇完整全文 Markdown（加 -o 可同时将 .md 文件导出到指定目录）
scu-litget text "10.1038/s41586-024-07487-w" --full -o .\downloads --compact
```

| 参数 | 说明 |
| :--- | :--- |
| `<identifier>` | 目标文献 URL、DOI、PMID、PMCID、Elsevier PII 或 arXiv ID。 |
| `--outline` | 返回文档章节大纲、层级、字符数与 1-based 行号区间（未指定 `--lines`/`--sections`/`--full` 时默认启用）。 |
| `--lines <RANGE>` | 按 1-based 闭区间提取行段，支持 `120:260`、`120-260`、`120:`、`:200` 或单行 `120`（与 `--sections`/`--outline`/`--full` 互斥）。 |
| `--sections <LIST>` | 逗号分隔的章节标题匹配词（不区分大小写，自动合并包含下属子标题正文，如 `"Methods,Discussion"`；与 `--lines`/`--full` 互斥）。 |
| `--full` | 直接在 JSON `data.content` 中返回整篇完整全文 Markdown（与 `--outline`/`--lines`/`--sections` 互斥）。 |
| `--max-chars <N>` | 限制返回正文的字符上限，超出时自动截断并标记 `truncated: true`。 |
| `-o, --output <DIR>` | 可选，同时将全文（`--full` 时）或当前渲染视图安全导出为 `<DIR>/<slug>.md`。 |
| `--refresh`（`--no-cache`） | 忽略本地已缓存的 L2 全文，强制通过机构通道重新抓取转换。 |
| `--headed` | 强制以可见浏览器窗口运行（用于桌面环境下人工配合完成站点访问验证）。 |
| `--no-auto-login` | 会话过期时不执行账号密码自动登录，仅尝试无损 SSO 续期。 |

#### （3）`scu-litget assets` —— [L3] 资产稳定句柄清单探测与按需/全量导出

```powershell
# 探测可用资产句柄清单（默认模式，不下载二进制文件）
scu-litget assets "10.1038/s41586-024-07487-w" --compact

# 按句柄 ID、资产类别或图表名称精确导出
scu-litget assets "10.1038/s41586-024-07487-w" --download --ids "fig-1,supp-1" -o .\downloads --compact
scu-litget assets "10.1038/s41586-024-07487-w" --download --types figures,supplements -o .\downloads --compact
scu-litget assets "10.1038/s41586-024-07487-w" --download --names "Figure 1,Extended Data Fig. 1" -o .\downloads --compact

# 一键下载该文献探测到的全部资产（原版 PDF + 全部高清图表 + 全部补充材料）
scu-litget assets "10.1038/s41586-024-07487-w" --download --all -o .\downloads --compact
```

| 参数 | 说明 |
| :--- | :--- |
| `<identifier>` | 目标文献 URL、DOI、PMID、PMCID、Elsevier PII 或 arXiv ID。 |
| `--probe` | 仅探测并返回句柄清单（未指定 `--download`/`--all` 时的默认行为；与 `--download`、`--all` 互斥）。 |
| `--download` | 下载导出模式（必须配合 `--ids`、`--types`、`--names` 之一，或配合 `--all`）。 |
| `--all` | **全部下载**：一次性导出该文献清单中的全部资产（含 PDF、全部高清原图与全部补充材料；可写作 `--download --all` 或简写 `--all`，不可与 `--ids`/`--types`/`--names` 混用）。 |
| `--ids <LIST>`（`--id`） | 逗号分隔的稳定句柄 ID 或文件名（如 `"fig-1,ext-fig-1,supp-1,pdf-main"`）。 |
| `--types <LIST>` | 逗号分隔的资产类别过滤，可选值：`pdf`、`figures`、`supplements`、`tables`。 |
| `--names <LIST>` | 逗号分隔的标签或文件名匹配（带数字边界保护，如 `"Figure 1"` 不会误匹配 `"Figure 11"` 或 `"Extended Data Fig. 1"`）。 |
| `-o, --output <DIR>` | 导出文件目标目录（默认读取 `default_output_dir` 或 `./downloads`）。 |
| `--refresh`（`--no-cache`） | 忽略本地缓存的 L3 句柄清单，重新打开文章页探测。 |
| `--headed` | 强制以可见浏览器窗口运行。 |
| `--no-auto-login` | 禁用凭据自动登录。 |

#### （4）`scu-litget pdf` —— [L3] 原版 PDF 快捷下载与完整性校验

```powershell
scu-litget pdf "10.1038/s41586-024-07487-w" [-o .\downloads] [--refresh] [--headed] [--no-auto-login] [--compact]
```

| 参数 | 说明 |
| :--- | :--- |
| `<identifier>` | 目标文献 URL、DOI、PMID、PMCID、Elsevier PII 或 arXiv ID。 |
| `-o, --output <DIR>` | PDF 保存目录（默认 `./downloads`，文件名为 `<canonical_slug>.pdf`，强制校验 `%PDF-` 文件头与页数）。 |
| `--refresh`（`--no-cache`） | 即使目标目录已存在校验有效的同名 PDF，仍强制重新下载覆盖。 |
| `--headed` | 强制以可见浏览器窗口运行。 |
| `--no-auto-login` | 禁用凭据自动登录。 |

---

### 3.2 人工交互、统一身份认证与凭据管理命令

> **安全红线**：严禁通过命令行参数明文传递密码（如 `--password xxx` 会被直接拦截拒绝）。交互终端请直接按隐藏回显提示输入密码；自动化脚本请通过标准输入管道配合 `--password-stdin` 传入。

#### （1）`scu-litget open` —— 桌面可见浏览器人工辅助（CARSI 首次绑定 / 访问验证）

```powershell
scu-litget open "<identifier>" [--carsi | --webvpn] [--compact]
```
- 在桌面图形环境打开可见的持久化浏览器窗口访问目标文献，人工完成操作并关闭浏览器窗口后，Cookie 会话会自动同步保存：
  - 不加通道参数：按自动判定的通道打开；
  - `--carsi`：强制走 CARSI 机构登录页打开（适用于不支持自动直跳的长尾出版商首次选择四川大学授权）；
  - `--webvpn`：强制走川大 WebVPN 通道打开（与 `--carsi` 互斥）。

#### （2）`scu-litget auth` —— 会话状态、终端登录、加密存密与注销

```powershell
# 查看当前登录态、凭据掩码与冷却状态（加 --renew 可在过期时尝试无损 SSO 续期）
scu-litget auth status [--renew] [--compact]

# 人工终端交互式登录（极端风控下支持终端 24-bit 彩色字符画验证码及短信/动态口令二次验证）
scu-litget auth login [--username 2024xxxxxx] [--save | --no-save]

# 非交互管道安全保存加密凭据（不触发立即登录）
$pwd | scu-litget auth save --username 2024xxxxxx --password-stdin --compact

# 退出当前持久会话（加 --forget 同时擦除已保存的加密凭据文件 credentials.enc）
scu-litget auth logout [--forget] [--compact]
```

| 子动作 / 参数 | 说明 |
| :--- | :--- |
| `status` | 查看认证存活状态、掩码学工号、冷却剩余秒数；加 `--renew` 在 WebVPN 会话过期时尝试免密无损续期。 |
| `login` | 执行直连统一身份认证登录；支持 `--username <学工号>`、`--password-stdin`、`--save`（成功后加密保存凭据）或 `--no-save`（仅建立本次会话不保存密码）。 |
| `save` | 将学工号与密码加密写入 `credentials.enc`（必须指定 `--username <学工号>`，密码由交互隐藏输入或 `--password-stdin` 提供）。 |
| `logout` | 清除本地 WebVPN/CARSI Cookie 与短期续期令牌；加 `--forget` 一并彻底擦除加密凭据。 |

---

### 3.3 初始化、自检、缓存、Skill 与全生命周期运维命令（人工管理）

#### （1）`scu-litget init`（别名 `onboard`、`setup`）—— 环境准备与凭据初始化

```powershell
scu-litget init                                        # 交互式完整初始化（校验前置环境、建私有运行时、装内核、装 Skill 并录入凭据）
scu-litget init --skip                                 # 跳过凭据录入（下次在交互终端运行抓取命令时会自动提醒重入）
scu-litget init --force [--no-login]                   # 强制重新录入并覆盖已有凭据（--no-login 仅保存不立即联网验证）
$pwd | scu-litget init --username 2024xxxxxx --password-stdin  # 非交互环境一步完成初始化与凭据录入
```

| 参数 | 说明 |
| :--- | :--- |
| `--skip`（`--no-init`） | 跳过账号密码录入步骤，仅完成运行时依赖与 Skill 准备。 |
| `--force` | 即使已配置过加密凭据也强制重新录入覆盖。 |
| `--no-login` | 保存凭据后不立即发起在线登录校验。 |
| `--browser <MODE>` | 浏览器内核准备模式：`install`（默认下载校验）、`skip`（跳过内核下载）或 `none`（跳过整个私有运行时构建）。 |
| `--skill-dir <DIR>` | 将受管 Skill 部署至自定义目录而非默认的 `~/.agents/skills/scu-litget`。 |
| `--username <ID>` | 非交互配合 `--password-stdin` 时指定川大学工号，或作为交互输入默认值。 |
| `--password-stdin` | 从标准输入首行读取密码（专供非交互脚本初始化使用）。 |
| `--install-self` | 将当前执行的二进制复制安装至 `<根目录>/bin` 并注册全局垫片与用户级 `PATH`（记入 `manifest.json`）。 |

#### （2）`scu-litget doctor` —— 环境与健康度全面诊断

```powershell
scu-litget doctor [--compact]
```
输出宿主前置环境（Python 版本、`uv`、系统运行库/字体与手动修复建议）、私有虚拟环境与浏览器内核状态、认证与冷却状态、缓存占用及 `manifest.json` 完整性报告。

#### （3）`scu-litget cache` —— 本地文献缓存查看与清理

```powershell
scu-litget cache status [--compact]   # 查看当前缓存目录、文献条目数、占用空间（MB）与配额上限（默认子动作）
scu-litget cache clean [--compact]    # 一键清空全部已缓存的 L1 元数据、L2 全文与 L3 句柄清单
```

#### （4）`scu-litget install-skill` / `uninstall-skill` —— 单独管理外部 Agent Skill

```powershell
scu-litget install-skill [--skill-dir <DIR>] [--compact]     # 释放或刷新受管 SKILL.md 并记录 SHA256 至 manifest.json
scu-litget uninstall-skill [--skill-dir <DIR>] [--compact]   # 移除已记录的外部受管 SKILL.md
```

#### （5）`scu-litget upgrade`（别名 `update`）—— 增量自更新

```powershell
scu-litget upgrade [--force] [--browser install|skip] [--compact]  # 从远端 GitHub Releases 校验 SHA256 在线升级（--force 强制重拉同版本包）
scu-litget upgrade --local [REPO_DIR] [--browser install|skip]     # 从本地源码仓库编译（默认当前目录）并增量更新本机安装
```
> 若检测到另一个 `scu-litget` 进程正在运行，程序会返回 `runtime_busy`（退出码 `4`）提示等待当前任务结束后再更新。

#### （6）`scu-litget uninstall` —— 零残留彻底卸载

```powershell
scu-litget uninstall [--yes] [--compact]
```
一步终止内部受管残留进程，严格依据 `manifest.json` 回滚清除外部受管 Skill、全局入口垫片与用户级 `PATH` 注入项，并彻底删除整个内部根目录（`--yes` 为脚本兼容确认参数）。

---

## 4. 退出码速查表

| 退出码 | 错误类别 (`error.kind`) | 说明 |
| :--- | :--- | :--- |
| `0` | — | 执行成功（`ok: true`）。 |
| `1` | `input` | 文献标识符无法识别、命令行参数冲突或导出路径越界。 |
| `2` | `init_required` / `scu_auth_required` | 尚未初始化凭据（非交互环境立即快速失败）、处于防锁号冷却熔断期、验证码需人工输入或上游要求二次验证。 |
| `3` | `human_verification_required` | 目标出版商站点要求人工访问验证，且可视窗口无法拉起或窗口内验证未完成（`reason=gui_unavailable` 表示当前运行环境无法拉起窗口；可在具备图形界面的终端加 `--headed` 重试）。 |
| `4` | `environment_unavailable` / `browser_busy` / `runtime_busy` / `gui_unavailable` | 宿主前置环境缺失、私有浏览器内核未安装、会话互斥锁正被占用、`upgrade` 时程序正在运行或无桌面环境调用 `open`。 |
| `5` | `service` | 目标页面无可用全文/PDF、资产下载校验未通过或上游网络异常（附带 URL、阶段与 HTTP 状态码诊断信息）。 |
| `6` | `config` | `config.json` 格式损坏、误含明文凭据字段或根目录权限无法写入。 |
