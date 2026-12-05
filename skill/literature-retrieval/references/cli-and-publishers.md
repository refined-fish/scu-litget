# `litget` CLI、配置与 SCU 路由参考

## 1. 命令

| 命令 | 关键参数 | 说明 |
| :--- | :--- | :--- |
| `litget info <id>` | `--compact` | 解析 DOI/PMID/PMCID/arXiv/PII/URL，返回元数据、出版商与 SCU 路由建议。 |
| `litget pdf <id>` | `-o <dir>`、`--headed`、`--no-auto-login` | 下载并校验 PDF；`--headed` 用于人工完成挑战。 |
| `litget text <id>` | `-o <dir>`、`--outline`、`--sections <csv>`、`--max-chars <N>`、`--headed` | 从 SCU 页面/PDF 提取 Markdown。 |
| `litget assets <id>` | `--probe` / `--download`、`--types figures,supplements`、`--names <csv>`、`-o <dir>`、`--pdf <path>`、`--headed` | 探测/下载图表与补充材料。 |
| `litget open <id>` | `--webvpn` / `--carsi` | 打开可见浏览器，人工完成 CARSI 机构绑定。 |
| `litget init` | `--skip`、`--force`、`--no-login` | 首次配置：保存账号密码；跳过则下次启动提醒。 |
| `litget auth <op>` | `login`、`status`、`logout`、`--forget`、`--renew` | 管理登录会话；`--forget` 删除配置中的密码。 |
| `litget setup` | `--no-init`、`--claude`、`--codex` | 安装 Skill、检查组件、进入初始化。 |
| `litget doctor` | `--compact` | 检查配置、CloakBrowser 内核、系统库、登录态。 |

## 2. 配置文件

- Windows：`%APPDATA%\scu-lit\config.json`
- Linux：`~/.config/scu-lit/config.json`

```json
{
  "version": 1,
  "account": { "username": "2024xxxxxx", "password": "******" },
  "browser": { "headless": true, "challenge_wait_sec": 30 },
  "network": { "timeout_sec": 25 },
  "login": { "auto": true }
}
```

- 含明文密码；Windows 当前用户 ACL，Linux `0600`；勿提交/同步。
- 环境变量覆盖：`LITGET_SCU_USERNAME`、`LITGET_SCU_PASSWORD`、`LITGET_CONFIG_DIR`、`LITGET_DATA_DIR`。
- 数据目录（会话、profile、CloakBrowser 内核、日志）：
  - Windows：`%LOCALAPPDATA%\scu-lit`
  - Linux：`~/.local/share/scu-lit`

## 3. 认证

登录顺序：

1. 复用 `storage_state.json` 中的 WebVPN 会话；
2. 静默 SSO 续期；
3. 配置中的账号密码；
4. 本地 OCR 识别验证码；失败回退人工。

退出码：

- `2`：需要登录/凭据；
- `3`：人机验证无法自动完成；
- `4`：CloakBrowser/内核不可用；
- `5`：网络/服务错误；
- `1/6`：输入/配置错误。

## 4. SCU 通道路由

### WebVPN v2

```text
escaped_host = host.lower().replace("-", "--").replace(".", "-")
https://https-{escaped_host}-443.webvpn.scu.edu.cn/{path}
```

- 白名单域名直接走 WebVPN；
- Elsevier/Lancet/Cell（`10.1016/*`）解析 PII，重写到
  `www.sciencedirect.com/science/article/pii/{PII}`；
- 非白名单或需要机构选择 → CARSI。

### CARSI

- 首次可能需要人工选择四川大学；
- 使用 `litget open <id> --carsi` 打开可见浏览器完成；
- Cookie 保存到 `storage_state.json`，后续复用。

## 5. 浏览器与挑战

- 固定 CloakBrowser 0.6.5（Playwright 1.62）；内核在私有缓存。
- 挑战页先等待；失败时桌面 `--headed`，无 GUI 服务器返回错误。
- 不自动升级到 0.7+（需要 license）。
- `litget doctor` 可检查内核、系统库和配置。
