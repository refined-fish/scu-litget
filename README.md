# scu-lit / litget

`litget` 是一个面向 AI Agent 与本地工作流的命令行工具：根据已确定的 DOI、PMID、PMCID、arXiv ID、Elsevier PII 或出版商 URL，获取文献的 PDF、正文、图表和补充材料。出版商内容通过四川大学 WebVPN / CARSI 获取；arXiv 使用其规范页面/PDF。

调用方先确定要哪篇文献，然后把 DOI、PMID、PMCID、arXiv ID、Elsevier PII 或出版商 URL 交给 `litget`。它不负责关键词检索或文献发现。

> 本 README 只保留简要介绍与使用方法。架构以 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 为准；项目治理原则以本地 `docs/PRINCIPLES.local.md` 为准。

---

## 安装

要求：Windows 10/11 x64 或 Linux x64（含无桌面服务器）；不需要 Docker。安装脚本会处理 Python、uv、Playwright、CloakBrowser、OCR 和 Skill。

**Windows PowerShell**

```powershell
irm https://raw.githubusercontent.com/refined-fish/scu-lit/main/scripts/install.ps1 | iex
# 可选：-SkipInit 跳过首次配置；-Browser skip 不安装浏览器
```

**Linux**

```bash
curl -LsSf https://raw.githubusercontent.com/refined-fish/scu-lit/main/scripts/install.sh | bash
# 可选：--skip-init / --browser=skip
```

安装完成后会自动进入首次配置。

> 从 0.3 升级：旧版 keyring 凭据不会自动迁移；升级后运行一次 `litget init --force` 重新录入账号密码。

---

## 首次配置

```powershell
litget init          # 输入川大学工号与密码；可选择立即验证登录
litget init --skip   # 跳过；下次启动 litget 时再次提醒
```

- 账号密码保存在用户配置目录的 `config.json`，不写入安装目录或仓库。
- 登录验证码由本地 OCR 自动识别；失败时回退到终端字符画人工输入。
- 配置路径：
  - Windows：`%APPDATA%\scu-lit\config.json`
  - Linux：`~/.config/scu-lit/config.json`

---

## 使用

所有命令输出 UTF-8 JSON；加 `--compact` 输出单行，适合 Agent。

```powershell
# 元数据、出版商与 SCU 路由建议
litget info "10.1016/j.phrs.2025.xxxxxx" --compact

# 下载并校验原版 PDF
litget pdf "10.1016/j.phrs.2025.xxxxxx" -o .\downloads --compact

# 获取正文 Markdown（先看大纲，再取章节）
litget text "PMC7759461" --outline -o .\downloads --compact
litget text "PMC7759461" --sections "Methods,Results" --max-chars 20000 -o .\downloads --compact

# 探测/下载高清图与补充材料
litget assets "PMC7759461" --probe --compact
litget assets "PMC7759461" --download --types figures -o .\downloads --compact

# 人工完成 CARSI 机构绑定（桌面环境）
litget open "10.1126/science.xxxxxx" --carsi

# 诊断
litget doctor --compact
```

遇到 Cloudflare/人机验证时，桌面环境可加 `--headed` 在可见浏览器中完成一次验证；无 GUI 服务器会返回明确错误码，不会静默失败。

---

## 配置

`config.json` 示例见 [config.example.json](config.example.json)。

```json
{
  "version": 1,
  "account": { "username": "2024xxxxxx", "password": "******" },
  "browser": { "headless": true, "challenge_wait_sec": 30 },
  "network": { "timeout_sec": 25 },
  "login": { "auto": true, "captcha_ocr": true }
}
```

- 配置文件含明文账号密码，已由项目所有者确认接受该风险；请勿提交、同步或分享该文件。
- Windows 使用当前用户 ACL，Linux 使用 `0600`。
- 服务器/Agent 可用环境变量覆盖：`LITGET_SCU_USERNAME`、`LITGET_SCU_PASSWORD`、`LITGET_CONFIG_DIR`、`LITGET_DATA_DIR`。

---

## 登录与挑战处理

- 交互式终端冷启动：复用有效会话 → 静默 SSO 续期 → 配置中的账号密码 → OCR 验证码登录。
- Agent/非交互调用无有效会话时直接返回 `login_required`，提示先运行 `litget init`，不执行密码/OCR 流程。
- OCR 使用本地 `ddddocr`，不联网；失败回退人工。
- 挑战页固定使用 **CloakBrowser 0.6.5**（免 license 的旧内核）打开；Playwright 1.62 作为 API/执行层。
- CloakBrowser 内核安装在私有缓存，不覆盖系统 Chrome/Edge，也不会自动升级到 0.7+。
- 旧内核可能随时间失效；失败时使用 `--headed` 或等待后续版本迁移。

---

## 更新与卸载

```powershell
# 更新（重建环境、清理旧 Python 依赖）
powershell -File .\scripts\update.ps1

# 卸载（默认保留配置/凭据/会话）
powershell -File .\scripts\uninstall.ps1

# 彻底清理（含配置/凭据/会话）
powershell -File .\scripts\uninstall.ps1 -Purge
```

Linux 对应 `scripts/update.sh`、`scripts/uninstall.sh`。

---

## 平台说明

- 首期支持 Windows x64、Linux x64；ARM 暂不承诺。
- Linux 无桌面服务器不需要 Xvfb 即可运行 headless；若缺少 Chromium 系统库，`litget doctor` 会给出 apt 包列表，安装脚本不会静默 sudo。
- 不使用 Docker。

---

## 更多

- 架构与模块维护：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 浏览器选型与版本锁定：[docs/browser-engine.md](docs/browser-engine.md)
- 登录/OCR 设计：[docs/auth-design.md](docs/auth-design.md)
- 本地治理原则：`docs/PRINCIPLES.local.md`（仅本地，人工授权修改）
- 历史开发记录：`docs/dev/`
