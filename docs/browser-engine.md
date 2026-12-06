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
  1. 动态等待门禁（`js_interstitial_challenge`）：无头模式下自动等待消解（默认最长 `30s`）；
  2. 静态访问限制（`waf_access_restricted`）、交互验证门禁（`interactive_verification_gate`）或动态等待超时：
     - **桌面图形可交互终端**（`has_gui && is_tty`，或显式传入 `--headed`）：自动降级拉起可视化浏览器窗口（`--headed`）供人工完成验证并同步写回 Cookie；
     - **无图形环境（Headless Server）或非交互环境（Agent / 管道调用）**：立即快速失败，返回退出码 `3`（`human_verification_required`）。

## 3. 结构化失败诊断与反污染校验

- 任何抓取失败均拒绝静默返回空内容，在 `error.details` 中输出：`url`、`stage`、`challenge_type`、`http_status`、`scu_channel` 与 `browser`。
- L2 全文落盘前校验有效字符长度与门禁特征；L3 PDF 导出强制执行 `%PDF-` 魔数与 `PyMuPDF` 页数校验；L2 PDF 转 Markdown 过程中的临时 PDF 文件在提取完毕后立即删除，不在缓存目录驻留重型二进制文件。
