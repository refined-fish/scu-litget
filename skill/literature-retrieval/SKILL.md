---
name: literature-retrieval
description: >-
  Use when a DOI, PMID, PMCID, arXiv ID, Elsevier PII, or publisher URL is already
  known and the user needs the article's PDF, full-text Markdown, figures, or
  supplementary materials through Sichuan University (SCU) institutional access
  (WebVPN / CARSI). This skill drives the `litget` CLI; it does not perform
  keyword search or literature discovery.
---

# SCU Institutional Literature Retrieval (`litget`)

`litget` 只负责一件事：**用四川大学机构身份获取已确定文献的 PDF / 正文 / 图表 / 补充材料**。调用方先确定要哪篇文献，再把标识符交给它。

## 输入契约

支持：

- DOI：`10.1016/j.phrs.2025.xxxxxx`
- PMID / PMCID
- arXiv ID
- Elsevier PII
- 出版商文章 URL

如果用户只有关键词、没有具体文献，本 Skill 不负责检索；请让用户先用其自行安装的检索工具确定 DOI/URL。

## 命令

所有命令输出 UTF-8 JSON；Agent 调用时加 `--compact`。

```bash
# 1. 元数据、出版商、SCU 路由建议
litget info "<id>" --compact

# 2. 下载并校验 PDF
litget pdf "<id>" -o "<workspace_dir>" --compact

# 3. 正文 Markdown
litget text "<id>" --outline -o "<workspace_dir>" --compact
litget text "<id>" --sections "Methods,Results" --max-chars 25000 -o "<workspace_dir>" --compact

# 4. 图表/补充材料
litget assets "<id>" --probe -o "<workspace_dir>" --compact
litget assets "<id>" --download --types figures -o "<workspace_dir>" --compact
litget assets "<id>" --download --types supplements --names "mmc1" -o "<workspace_dir>" --compact
```

遇到人机验证时，桌面环境可加 `--headed`；无 GUI 服务器会返回错误码，不要反复重试。

## 认证与 OCR

- 首次使用由用户运行 `litget init`（安装器也会自动进入）输入账号密码；凭据保存在用户配置文件。
- 冷启动无有效会话时，`litget` 自动：复用会话 → 静默 SSO → 配置中的账号密码 → 本地 OCR 验证码。
- 验证码 OCR 失败会回退终端人工输入；非交互环境返回 `scu_auth_required`（退出码 2）。
- Agent 不应读取、转写或自行输入验证码；让 `litget` 的 OCR/人工回退处理。

## 错误处理

- `scu_auth_required`（2）：需要用户运行 `litget auth login` 或更新配置。
- `human_verification_required`（3）：CloakBrowser 未能通过挑战；桌面用 `--headed`，服务器提示用户在桌面处理。
- `browser_unavailable`（4）：CloakBrowser/内核不可用；建议 `litget doctor`。
- `service`（5）：网络/出版商错误；可重试一次，不要循环。
- 输入/配置错误（1/6）：检查标识符或配置文件。

## 边界

- 只使用 SCU 机构通道；不判断 OA/非 OA，不做公开全文抓取。
- 不做文献发现、关键词检索、跨库聚合。
- 不负责安装其他检索工具。
- 不承诺所有出版商全自动；旧版 CloakBrowser 内核失效时按错误提示人工处理。

更多 CLI 参数、配置项与出版商路由见 [cli-and-publishers.md](./references/cli-and-publishers.md)。
