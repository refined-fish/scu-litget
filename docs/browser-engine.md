# 专用浏览器运行时、挑战降级与诊断设计

- 状态：已落地（v1.0.0）
- 上层原则：`docs/PRINCIPLES.local.md`；整体架构：[docs/ARCHITECTURE.md](ARCHITECTURE.md)。

## 1. 版本锁定与私有隔离托管

| 组件 | 锁定版本 | 托管位置与约束 |
| :--- | :--- | :--- |
| CloakBrowser | `==0.6.5` | 免商业授权且免注册 Key 的 Chromium 146 内核；私有托管于 `<ROOT>/runtime/browser/`，强制 `CLOAKBROWSER_AUTO_UPDATE=false`，未经人工授权禁止跨版本升级 |
| Playwright | `==1.62.0` | 安装于 `<ROOT>/runtime/venv/`（安装全程 `--no-cache` 零外部缓存残留） |
| 对外诊断代号 | `chromium-146 (engine/0.6.5)` | 面向 CLI JSON 输出采用中性版本标识，不暴露底层敏感词汇 |

- 宿主前置环境（Linux 系统图形/安全动态库与字体、Windows 系统运行库、宿主 `Python 3.11~3.13` 或全局 `uv`）复用宿主已有环境，缺失或版本不兼容时由 `scu-litget doctor` / `init` 精准输出手动安装指引。

## 2. 并发管控与挑战降级策略

- **单实例互斥锁**：浏览器 Profile（`<ROOT>/runtime/browser-profile/`）与认证会话受 `<ROOT>/state/session.lock` 跨进程互斥锁串行保护；并发冲突返回退出码 `4`（`browser_busy`）。
- **分级挑战处理**：
  1. 动态等待门禁（`js_interstitial_challenge`）：无头模式下自动等待消解，并对 Cloudflare Turnstile 尝试一次可见交互（不处理 reCAPTCHA/hCaptcha 图像题），默认最长 `30s`；
  2. 交互验证门禁（`interactive_verification_gate`）、静态访问限制（`waf_access_restricted`）或动态等待超时：
     - **能否拉起窗口由实际启动结果决定**：不预先依赖 `has_gui` / `is_tty` 判定；主控把 headed 兜底交给 worker 实际尝试启动可视窗口，成功则拉起窗口等待人工完成验证（最长 `120s`）并同步写回 Cookie；
     - **headed 启动失败（无图形环境 / 服务会话 / 无窗口站权限）**：立即快速失败，返回退出码 `3`（`human_verification_required`），错误 `reason` 标记为 `gui_unavailable`；
  3. 硬性访问限制（`access_blocked`）或 Cloudflare 源站不可达（`cf_origin_unreachable`）：属于不可点击的上游限制，立即以退出码 `5`（`service`）返回结构化诊断，不再弹窗空等。
- **CARSI 通道回退**：当 L1 路由选择 WebVPN，而 WebVPN 返回硬性限制、源站不可达、未消解挑战，或 HTTP 401/403/418/429、导航超时、正文/PDF 提取失败时，worker 会在已生成 `carsi_sso_url` 与直连出版商 URL 的前提下，自动用同一文献重试一次 CARSI。回退成功后写回 CARSI Cookie；L1 路由卡仍保留 WebVPN 选择，后续调用会先试 WebVPN，再复用已绑定的 CARSI 会话。

## 3. 结构化失败诊断与反污染校验

- 任何抓取失败均拒绝静默返回空内容，在 `error.details` 中输出：`url`、`stage`、`challenge_type`、`http_status`、`scu_channel` 与 `browser`。
- L2 全文落盘前校验有效字符长度与门禁特征；L3 PDF 导出强制执行 `%PDF-` 魔数与 `PyMuPDF` 页数校验；L2 PDF 转 Markdown 过程中的临时 PDF 文件在提取完毕后立即删除，不在缓存目录驻留重型二进制文件。
