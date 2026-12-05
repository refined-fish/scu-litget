# 浏览器与挑战处理设计

- 状态：已落地（2026-12-06）
- 约束：固定使用 CloakBrowser `0.6.5` 与 Playwright `1.62.0`（未经人工授权不跨版本升级）。
- 上层原则：`docs/PRINCIPLES.local.md`；整体架构：`docs/ARCHITECTURE.md`。

## 1. 组件锁定

| 组件 | 版本 | 角色 |
| :--- | :--- | :--- |
| CloakBrowser | `0.6.5` | 唯一反检测 Chromium 内核（免商业 license 的最后版本） |
| Playwright | `1.62.0` | 浏览器协议与上下文驱动层（`1.65+` 与 `cloakbrowser 0.6.5` 内部模块不兼容） |
| ddddocr | `1.6.1` | 统一身份认证图形验证码本地离线 OCR |

- 运行时默认注入 `CLOAKBROWSER_AUTO_UPDATE=false` 并将启动期无关输出重定向至日志流，禁止后台自动更新内核或向标准输出打印升级提示干扰 JSON 解析。
- 内核下载至项目私有目录（Windows `%LOCALAPPDATA%\scu-litget\browser\cloakbrowser`，Linux `~/.local/share/scu-litget/browser/cloakbrowser`），绝不覆盖系统 Chrome/Edge 或共享 Playwright 缓存。

## 2. 挑战检测与人工兜底流程

```text
打开 WebVPN / CARSI 目标出版商页
  ├─ 动态 JS 挑战（如 Cloudflare Turnstile / "Just a moment..." / "请稍候…"）
  │    └─ 自动轮询等待通过（默认最长 30 秒，可由 browser.challenge_wait_sec 配置）
  ├─ 静态 WAF 拦截页（如剥离巨型内联 <style> 后检出 ::CLOUDFLARE_ERROR_1000S_BOX::）
  │    └─ 无头模式不空等 30 秒，立即进入兜底判定
  └─ 未自动通过时：
       ├─ 桌面环境加 `--headed` → 打开可见窗口等待本人完成验证并持久化 Cookie
       └─ 无头 / 无 GUI 服务器 → 快速返回退出码 3 (`human_verification_required`)
```

## 3. 失败可诊断性要求

任何抓取或验证失败均拒绝静默返回空内容，在 `error.details` 中结构化输出：
- `url`：实际受阻页面 URL；
- `challenge_type`：挑战或拦截分类（如 `cloudflare_challenge`、`cloudflare_waf_block`、`captcha_challenge`）；
- `browser`：`cloakbrowser-0.6.5`；
- `http_status`：上游页面或 PDF 请求的实际 HTTP 状态码（如 `403`、`418`）。
