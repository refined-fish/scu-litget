# scu-litget

`scu-litget` 是一个面向 AI Agent 与本地工作流的四川大学机构文献获取命令行工具：根据已知的目标出版商文献标识符（DOI、PMID、PMCID、Elsevier PII 或出版商文章 URL），通过四川大学机构权限通道（WebVPN / CARSI）稳定获取文献的 PDF、结构化正文（Markdown）、高清图表与补充材料。

`scu-litget` 专职处理需经四川大学机构通道访问的非公开出版商文献，不负责关键词检索、文献发现或公开预印本（如 arXiv）抓取。

> 本 README 仅保留项目简介与使用方法。架构设计见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)；本地治理基准以 `docs/PRINCIPLES.local.md` 为准。

---

## 安装

要求：Windows 10/11 x64 或 Linux x64（含无桌面 SSH 服务器）；无需 Docker，无需预装系统 Chrome/Edge。安装脚本会自动部署 Python 运行时、`uv`、Playwright `1.62`、CloakBrowser `0.6.5` 内核、本地验证码 OCR 与全局 Agent Skill。

**方式 A：已有 `uv` 环境（推荐，纯原生命令）**

```powershell
uv tool install --python 3.12 git+https://github.com/refined-fish/scu-lit.git
scu-litget setup
```

**方式 B：全新机器一键引导脚本（自动安装 `uv` + 主程序 + 浏览器内核 + Skill）**

```powershell
# Windows PowerShell
irm https://raw.githubusercontent.com/refined-fish/scu-lit/main/scripts/install.ps1 | iex

# Linux
curl -LsSf https://raw.githubusercontent.com/refined-fish/scu-lit/main/scripts/install.sh | bash
```

安装完成后会自动引导首次配置（可跳过；若跳过，下次交互启动时会继续提醒）。

> **从旧版（0.2 / 0.3 / 0.4 `scu-lit`）升级**：先执行 `uv tool uninstall scu-lit`（若 0.2 曾连带安装且不再需要 `paper-search-mcp`，可一并执行 `uv tool uninstall paper-search-mcp`），再按上方命令安装 `scu-litget`；`scu-litget setup` 会自动清理旧版 `literature-retrieval` 全局 Skill 并无损迁移已有配置与缓存。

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

所有命令向标准输出打印 UTF-8 JSON；加 `--compact` 输出单行 JSON，便于 AI Agent 解析。

```powershell
# 解析出版商元数据与川大通道路由（WebVPN / CARSI）
scu-litget info "10.1038/s41586-024-07487-w" --compact

# 下载并校验出版商原版 PDF
scu-litget pdf "10.1038/s41586-024-07487-w" -o .\downloads --compact

# 获取结构化正文 Markdown（先查看章节大纲，再按需提取指定章节）
scu-litget text "10.1038/s41586-024-07487-w" --outline -o .\downloads --compact
scu-litget text "10.1038/s41586-024-07487-w" --sections "Abstract,Discussion" --max-chars 20000 -o .\downloads --compact

# 探测并下载高清原图与补充材料
scu-litget assets "PMC7759461" --probe --compact
scu-litget assets "PMC7759461" --download --types figures,supplements -o .\downloads --compact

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

```powershell
# 日常更新（推荐：直接由 uv 拉取最新提交并清理废弃依赖；下次运行 scu-litget 会自动同步全局 Skill）
uv tool upgrade scu-litget

# 彻底卸载（先清理私有内核缓存、受管 Skill、配置凭据与会话，再移除 uv 隔离环境）
scu-litget uninstall
uv tool uninstall scu-litget
```

仓库内仍保留 `scripts/update.ps1|sh` 与 `scripts/uninstall.ps1|sh` 供一键脚本调用或本地开发（`-Local` / `--local`）使用。

---

## 文档索引

- 整体架构设计：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 统一认证、直连免二次验证与无损续期设计：[docs/auth-design.md](docs/auth-design.md)
- 仿真浏览器与挑战兜底设计：[docs/browser-engine.md](docs/browser-engine.md)
- 本地治理原则：`docs/PRINCIPLES.local.md`（仅本地留存，人工授权修改）
- 历史开发归档：`docs/dev/`
