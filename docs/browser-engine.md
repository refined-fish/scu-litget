# 浏览器与挑战处理设计

- 状态：已落地（2026-12-05）
- 约束：只用 CloakBrowser 0.6.5；Playwright 锁定 1.62.0。
- 上层原则：`docs/PRINCIPLES.local.md`；整体架构：`docs/ARCHITECTURE.md`。

## 1. 结论

| 组件 | 版本 | 角色 |
| :--- | :--- | :--- |
| CloakBrowser | `0.6.5` | 唯一仿真浏览器内核；过 Cloudflare/人机挑战；执行页面操作 |
| Playwright | `1.62.0` | API/协议层；上下文、下载、Storage State |
| ddddocr | `1.6.1` | 登录验证码 OCR（本地） |

- CloakBrowser 0.6.5 是 0.7.0 之前最后一个**免 license key** 的版本；0.7+ 需要 key。
- 因此必须固定 `cloakbrowser==0.6.5` 和 `playwright==1.62.0`，**禁止自动跨版本升级**。
- 不使用标准 Playwright Chromium 作为挑战执行层；CloakBrowser 自带 Chromium 内核。
- 挑战处理固定由 CloakBrowser 0.6.5 完成。

## 2. 为什么锁定 Playwright 1.62

实测：

- `cloakbrowser==0.6.5` + `playwright==1.65.3` 导入失败：
  `ModuleNotFoundError: No module named 'playwright._impl._js_handle'`
- 换成 `playwright==1.62.0` 后可正常导入和使用。

MoviePilot 的固定组合也是：

- `cloakbrowser==0.6.5`
- `playwright==1.62.0`

参考：<https://github.com/jxxghp/MoviePilot>（`pyproject.toml`、`uv.lock`、`docs/development-setup.md`）。

## 3. 安装与缓存

- Python 包（wrapper）随 `scu-lit` 安装在 uv tool 隔离环境。
- Chromium 内核单独下载到项目私有缓存：
  - Windows：`%LOCALAPPDATA%\scu-lit\browser\cloakbrowser`
  - Linux：`~/.local/share/scu-lit/browser/cloakbrowser`
- 设置 `CLOAKBROWSER_CACHE_DIR` 指向该目录，避免污染 `~/.cloakbrowser` 或其他项目。
- 安装器执行等价于：
  ```bash
  python -m cloakbrowser install
  ```
- 安装清单记录内核版本、路径与二进制信息；更新/卸载只处理本工具安装的内核。

## 4. 挑战处理流程

```text
打开目标 URL
  → CloakBrowser 上下文
  → 等待 Cloudflare/JS 挑战自行通过（默认 30 秒）
  → 成功：继续解析页面 / 下载 PDF
  → 失败：
      桌面环境 → 提示 --headed，由本人完成一次验证
      无 GUI 服务器 → 返回 human_verification_required（退出码 3）
```

- 挑战等待时间可在 `config.json` 的 `browser.challenge_wait_sec` 调整。
- 不承诺所有出版商全自动。
- 0.6.5 内核会随时间老化；失效时只能：
  1. `--headed` 人工处理；
  2. 或由项目所有者授权迁移到 0.7+ 并提供 license。
- 不静默返回空正文/错误内容。

## 5. 版本与升级策略

- `cloakbrowser==0.6.5`、`playwright==1.62.0` 写入依赖锁定与安装清单。
- `litget update` 不得把 `cloakbrowser` 升级到 0.7+；也不得在未回归的情况下升级 Playwright。
- CloakBrowser 内核版本/二进制信息变化时，必须显式更新清单并重跑：
  - 启动
  - 登录
  - 至少一个 Cloudflare 出版商页面
  - PDF 下载
- 跨 0.6.5 → 0.7+ 属于架构变更，需要项目所有者授权并更新 `PRINCIPLES.local.md` / 本文档。

## 6. 平台与系统库

- Windows x64：使用 CloakBrowser Windows 内核；无需系统 Chrome/Edge。
- Linux x64：headless 运行；需要 Chromium 常见系统库（如 `libnss3`、`libgbm1`、
  `libasound2`、字体等）。`litget doctor` 负责检测并给出 apt 命令；安装器不静默 sudo。
- 无 Docker。
- ARM 暂不承诺。

## 7. 已知风险

- 0.6.5 是旧内核，Cloudflare 策略更新后可能失效。
- 闭源二进制由上游提供；安装器只从官方渠道下载，不随本项目再分发。
- 部分出版商会要求真正的 CAPTCHA/短信；仍需人工。
- 出版商可能按 IP/频率风控；工具不负责规避账号级风控。
