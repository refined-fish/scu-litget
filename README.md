# scu-litget

`scu-litget` 是一个面向 AI Agent 与本地工作流的四川大学机构文献获取命令行工具：根据已知的目标出版商文献标识符（DOI、PMID、PMCID、Elsevier PII 或出版商文章 URL），通过四川大学机构权限通道（WebVPN / CARSI）稳定获取文献的 PDF、结构化正文（Markdown）、高清图表与补充材料。

`scu-litget` 专职处理需经四川大学机构通道访问的非公开出版商文献，不负责关键词检索、文献发现或公开预印本（如 arXiv）抓取。

> 本 README 仅保留项目简介与使用方法。架构设计见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)；本地治理基准以 `docs/PRINCIPLES.local.md` 为准。

---

## 安装

要求：Windows 10/11 x64 或 Linux x64（含无桌面 SSH 服务器）；无需 Docker，无需预装系统 Chrome/Edge。单条引导命令会自动准备 `uv` 与 `scu-litget` 主程序，并由主程序完成私有 CloakBrowser `0.6.5` 内核、本地验证码 OCR、全局受管 Skill 与首次配置初始化。

**单行引导安装（推荐，开箱即用）**

```powershell
# Windows PowerShell
irm https://raw.githubusercontent.com/refined-fish/scu-litget/main/scripts/install.ps1 | iex

# Linux
curl -LsSf https://raw.githubusercontent.com/refined-fish/scu-litget/main/scripts/install.sh | bash
```

**已有 `uv` 环境分步安装**

```powershell
uv tool install --python 3.12 git+https://github.com/refined-fish/scu-litget.git
scu-litget setup
```

安装完成后会自动引导首次配置（可跳过；若跳过，下次交互启动时会继续提醒）。

> **从旧版（0.2 / 0.3 / 0.4 `scu-lit`）迁移**：单行引导脚本会自动移除旧 `scu-lit` 环境（若 0.2 曾连带安装且不再需要 `paper-search-mcp`，可自行运行 `uv tool uninstall paper-search-mcp`）；`scu-litget setup` 会自动清理旧版 `literature-retrieval` 受管 Skill 并无损迁移已有配置与缓存。

---

## 首次配置

```powershell
scu-litget init          # 录入川大学工号与密码并可选立即验证会话
scu-litget init --skip   # 暂时跳过；下次交互启动时再次提醒
scu-litget init --force  # 更新已保存的学工号或密码
```

- 账号密码保存在当前用户私有配置目录（Windows：`%APPDATA%\scu-litget\config.json`；Linux：`~/.config/scu-litget/config.json`），不写入代码仓库或程序目录。
- 配置完成后，无论在交互式终端还是由 AI Agent 非交互后台调用，`scu-litget` 均会自动完成直连统一身份认证（本地 OCR 识别验证码）与无损会话续期，日常使用无需重复输入密码或短信验证码；若上游风控极端情况下要求二次认证，可在终端运行 `scu-litget auth login` 按提示输入短信或动态口令。

---

## 使用方法

所有命令向标准输出打印 UTF-8 JSON；加 `--compact` 输出单行 JSON，便于 AI Agent 解析。涉及持久化浏览器会话的命令（`pdf`、`text`、`assets`、`open`）共享同一配置目录锁，请串行执行，切勿并发调用。

```powershell
# 解析出版商元数据与川大通道路由（WebVPN / CARSI）
scu-litget info "10.1038/s41586-024-07487-w" --compact

# 下载并校验出版商原版 PDF
scu-litget pdf "10.1038/s41586-024-07487-w" -o .\downloads --compact

# 获取结构化正文 Markdown（先查看章节大纲，再按需提取指定章节）
scu-litget text "10.1038/s41586-024-07487-w" --outline -o .\downloads --compact
scu-litget text "10.1038/s41586-024-07487-w" --sections "Abstract,Discussion" --max-chars 20000 -o .\downloads --compact

# 探测并按需下载高清原图与补充材料
scu-litget assets "PMC7759461" --probe -o .\downloads --compact
scu-litget assets "PMC7759461" --download --types figures,supplements -o .\downloads --compact
scu-litget assets "PMC7759461" --download --types figures --names "Figure 1,Fig. 2" -o .\downloads --compact

# 桌面环境打开可见浏览器完成首次 CARSI 机构选择或人机验证
scu-litget open "10.1126/science.xxxxxx" --carsi

# 会话状态与环境自检
scu-litget auth status --renew --compact
scu-litget doctor --compact
```

遇到高强度人机验证拦截（退出码 `3`）时，桌面环境可加 `--headed` 在可见浏览器窗口完成一次验证；无图形界面的服务器会快速失败并返回包含 URL、挑战类型、浏览器标识与 HTTP 状态码的诊断 JSON。

---

## 配置文件与环境变量

配置模板见 [config.example.json](config.example.json)：

```json
{
  "version": 1,
  "account": { "username": "2024xxxxxx", "password": "******" },
  "browser": { "headless": true, "challenge_wait_sec": 30 },
  "network": { "timeout_sec": 25 },
  "login": { "auto": true, "captcha_ocr": true }
}
```

支持的环境变量覆盖（见 [.env.example](.env.example)）：
`SCU_LITGET_USERNAME`、`SCU_LITGET_PASSWORD`、`SCU_LITGET_CONFIG_DIR`、`SCU_LITGET_DATA_DIR`、`SCU_LITGET_OUTPUT_DIR`、`SCU_LITGET_LOG_LEVEL`、`SCU_LITGET_GUI`。

---

## 更新与卸载

安装完成后，升级与卸载均通过 `scu-litget` 内置命令一步完成，无需外部脚本：

```powershell
# 升级至最新版本（重建隔离环境、清理废弃旧依赖，并自动同步全局受管 Skill 与校验浏览器内核）
scu-litget update

# 本地源码仓库开发调试时，以可编辑模式更新全局环境
scu-litget update --local .

# 彻底卸载（一步清除受管 Skill、私有浏览器内核、配置凭据、会话缓存及自身 uv 隔离环境）
scu-litget uninstall

# 若卸载时希望保留已配置的账号密码与会话（例如准备稍后重装）
scu-litget uninstall --keep-config
```

---

## 文档索引

- 整体架构设计：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 统一认证、直连免二次验证与无损续期设计：[docs/auth-design.md](docs/auth-design.md)
- 仿真浏览器与挑战兜底设计：[docs/browser-engine.md](docs/browser-engine.md)
- 本地治理原则：`docs/PRINCIPLES.local.md`（仅本地留存，人工授权修改）
- 历史开发归档：`docs/dev/`
